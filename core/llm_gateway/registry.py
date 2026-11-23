"""Registry of LLM providers and models: routes, key access and validated changes.

No `openai`, no network. Changing functions only flush: the caller commits. API keys are stored
only encrypted (core/secrets_box.py); no error text contains a key or a base URL with credentials.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.config import Settings
from core.db.models import LLM_PROVIDER_KINDS, LlmModel, LlmProvider, LlmUsage
from core.db.settings import get_setting, set_setting
from core.llm_gateway.errors import LLMError
from core.llm_gateway.purposes import base_purpose
from core.secrets_box import SecretsKeyMissing, SecretUnreadable, decrypt, encrypt

ROUTES_KEY = "llm_routes"
ROUTE_KEYS = (
    "default",
    "extraction",
    "metric_run",
    "digest",
    "draft",
    "channel_quick",
    "profile",
    "theses",
    "forecast_link",
    "outcome_hint",
    "channel_view",
)
ROUTE_LABELS = {
    "default": "По умолчанию",
    "extraction": "Извлечение",
    "metric_run": "Пересчёт метрик",
    "digest": "Сводка",
    "draft": "Черновик",
    "channel_quick": "Быстрый анализ канала",
    "profile": "Профиль канала",
    "theses": "Тезисы",
    "forecast_link": "Привязка прогнозов к вопросам",
    "outcome_hint": "Подсказка исходов",
    "channel_view": "Взгляд автора",
}

MAX_NAME = 200
MAX_NOTE = 1000
MAX_KEY = 500
MAX_URL = 300
MAX_CHECK_TEXT = 1000
PRICE_KEYS = ("input", "input_cached", "output", "peak_multiplier")
# Plain http is allowed only for a local model server (Ollama and the like).
LOCAL_HTTP_HOSTS = ("localhost", "127.0.0.1", "host.docker.internal")


class LLMSetupError(ValueError):
    """Invalid input or a forbidden change; the text is Russian and has no secret values."""


@dataclass(frozen=True)
class ResolvedModel:
    model_id: int
    model_name: str
    label: str
    prices: dict[str, Any]
    peak_hours: list[list[int]]
    json_mode: bool
    max_output_tokens: int | None
    provider_id: int
    provider_name: str
    provider_kind: str
    base_url: str
    provider_updated_at: datetime


# --- reading -------------------------------------------------------------------------------------


def llm_routes(session: Session) -> dict[str, int | None]:
    """Routes from settings; every key of ROUTE_KEYS is present (missing or damaged: None)."""
    raw = get_setting(session, ROUTES_KEY)
    if not isinstance(raw, dict):
        raw = {}
    routes: dict[str, int | None] = {}
    for key in ROUTE_KEYS:
        value = raw.get(key)
        routes[key] = value if isinstance(value, int) and not isinstance(value, bool) else None
    return routes


def route_key(purpose: str) -> str:
    """Route of the purpose: its base purpose if that is a route, otherwise `default`."""
    base = base_purpose(purpose)
    return base if base in ROUTE_KEYS and base != "default" else "default"


def routed_model_id(session: Session, purpose: str) -> int | None:
    """Id of the model assigned to the purpose (`null` route means `default`)."""
    routes = llm_routes(session)
    return routes[route_key(purpose)] or routes["default"]


def resolve_model(session: Session, purpose: str, model_id: int | None = None) -> ResolvedModel:
    """Explicit `model_id`, else the route of the purpose, else `default`.

    A missing model, a disabled model or a disabled provider is an LLMError: the gateway never
    switches to another model by itself.
    """
    chosen = model_id if model_id is not None else routed_model_id(session, purpose)
    if chosen is None:
        raise LLMError("Не назначена модель LLM по умолчанию: откройте раздел «Модели LLM».")
    model = session.get(LlmModel, chosen)
    if model is None:
        raise LLMError(f"Модель LLM с номером {chosen} не найдена.")
    provider = session.get(LlmProvider, model.provider_id)
    if provider is None:  # unreachable: FK RESTRICT
        raise LLMError(f"У модели «{model.label}» нет провайдера.")
    if not model.is_enabled:
        raise LLMError(f"Модель «{model.label}» выключена.")
    if not provider.is_enabled:
        raise LLMError(f"Провайдер «{provider.name}» выключен.")
    return ResolvedModel(
        model_id=model.id,
        model_name=model.model_name,
        label=model.label,
        prices=dict(model.prices or {}),
        peak_hours=[list(p) for p in (model.peak_hours_utc or [])],
        json_mode=bool(model.json_mode),
        max_output_tokens=model.max_output_tokens,
        provider_id=provider.id,
        provider_name=provider.name,
        provider_kind=provider.kind,
        base_url=provider.base_url,
        provider_updated_at=provider.updated_at,
    )


def provider_api_key(provider: LlmProvider, settings: Settings) -> str | None:
    """Key of the provider: from the database; only `deepseek` falls back to DEEPSEEK_API_KEY.

    An unreadable ciphertext gives None (no fallback: the author must enter the key again).
    """
    if provider.api_key_enc:
        try:
            return decrypt(provider.api_key_enc, settings) or None
        except SecretUnreadable:
            return None
    if provider.kind == "deepseek" and settings.deepseek_api_key is not None:
        return settings.deepseek_api_key.get_secret_value() or None
    return None


def model_ready(session: Session, model_id: int, settings: Settings) -> str | None:
    """None if the model can be called, otherwise the reason (Russian)."""
    model = session.get(LlmModel, model_id)
    if model is None:
        return f"Модель LLM с номером {model_id} не найдена"
    provider = session.get(LlmProvider, model.provider_id)
    if provider is None:  # unreachable: FK RESTRICT
        return f"У модели «{model.label}» нет провайдера"
    if not model.is_enabled:
        return f"Модель «{model.label}» выключена"
    if not provider.is_enabled:
        return f"Провайдер «{provider.name}» выключен"
    if provider_api_key(provider, settings) is None:
        if provider.api_key_enc:
            return f"Ключ провайдера «{provider.name}» не читается: введите его заново"
        return f"У провайдера «{provider.name}» нет ключа"
    return None


def provider_secrets(session: Session) -> list[str]:
    """All readable keys of the providers (for redaction); unreadable ones are skipped."""
    secrets = []
    for enc in session.scalars(
        select(LlmProvider.api_key_enc).where(LlmProvider.api_key_enc.is_not(None))
    ):
        try:
            value = decrypt(enc)
        except SecretUnreadable:
            continue
        if value:
            secrets.append(value)
    return secrets


# --- validation ----------------------------------------------------------------------------------


def validate_base_url(raw: str | None) -> str:
    """https URL without credentials; http only for localhost, 127.0.0.1, host.docker.internal."""
    url = (raw or "").strip()
    if not url:
        raise LLMSetupError("Укажите адрес API (base URL).")
    if len(url) > MAX_URL:
        raise LLMSetupError(f"Адрес API слишком длинный (не больше {MAX_URL} символов).")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port  # raises ValueError on a bad port
    except ValueError:
        raise LLMSetupError("Адрес API не разобрать: проверьте его.") from None
    if parts.scheme not in ("http", "https") or not host:
        raise LLMSetupError("Адрес API должен начинаться с https:// и содержать имя хоста.")
    if parts.username is not None or parts.password is not None:
        raise LLMSetupError("В адресе API не должно быть имени и пароля: ключ вводится отдельно.")
    if parts.scheme == "http" and host not in LOCAL_HTTP_HOSTS and not _is_loopback(host):
        raise LLMSetupError(
            "Адрес API должен начинаться с https://. Адрес http:// разрешён только для "
            "localhost, 127.0.0.1 и host.docker.internal."
        )
    return url


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _clean(value: str | None, title: str, limit: int = MAX_NAME, *, required: bool = True) -> str:
    text = (value or "").strip()
    if required and not text:
        raise LLMSetupError(f"Укажите {title}.")
    if len(text) > limit:
        raise LLMSetupError(f"{title[0].upper()}{title[1:]} слишком длинное (не больше {limit}).")
    return text


def _clean_key(api_key: str | None) -> str:
    key = (api_key or "").strip()
    if not key:
        raise LLMSetupError("Укажите ключ API.")
    if len(key) > MAX_KEY:
        raise LLMSetupError(f"Ключ API слишком длинный (не больше {MAX_KEY} символов).")
    return key


def _encrypt_key(key: str) -> str:
    try:
        return encrypt(key)
    except SecretsKeyMissing as exc:
        raise LLMSetupError(str(exc)) from None


def _check_prices(prices: Any) -> dict[str, float]:
    if not isinstance(prices, dict):
        raise LLMSetupError("Цены заданы неверно.")
    out: dict[str, float] = {}
    for key in PRICE_KEYS:
        value = prices.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
            raise LLMSetupError(f"Цены: поле «{key}» должно быть неотрицательным числом.")
        out[key] = value
    if out["peak_multiplier"] < 1:
        raise LLMSetupError("Цены: множитель в пик не может быть меньше 1.")
    return out


def _check_peak_hours(peak_hours: Any) -> list[list[int]]:
    if not isinstance(peak_hours, list | tuple):
        raise LLMSetupError("Часы пик заданы неверно.")
    out = []
    for item in peak_hours:
        ok = isinstance(item, list | tuple) and len(item) == 2
        if ok:
            ok = all(isinstance(h, int) and not isinstance(h, bool) and 0 <= h <= 24 for h in item)
        if not ok:
            raise LLMSetupError("Часы пик: ожидаются интервалы [начало, конец] из часов 0–24.")
        out.append([item[0], item[1]])
    return out


def _check_max_tokens(value: int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 1_000_000:
        raise LLMSetupError("Лимит ответа: целое число от 1 до 1 000 000 или пусто.")
    return value


def _touch(row: LlmProvider | LlmModel) -> None:
    """Explicit `updated_at` (Python clock: `now()` of a transaction does not change inside it)."""
    row.updated_at = datetime.now(UTC)


# --- lookups and guards --------------------------------------------------------------------------


def _provider(session: Session, provider_id: int) -> LlmProvider:
    provider = session.get(LlmProvider, provider_id)
    if provider is None:
        raise LLMSetupError("Провайдер не найден.")
    return provider


def _model(session: Session, model_id: int) -> LlmModel:
    model = session.get(LlmModel, model_id)
    if model is None:
        raise LLMSetupError("Модель не найдена.")
    return model


def _forbid_if_assigned(session: Session, model: LlmModel) -> None:
    """A model that is in llm_routes (also `default`) cannot be switched off or deleted."""
    routes = llm_routes(session)
    for key in ROUTE_KEYS:
        if routes[key] == model.id:
            raise LLMSetupError(
                f"Модель «{model.label}» назначена на задачу «{ROUTE_LABELS[key]}». "
                "Сначала назначьте другую модель."
            )


# --- providers -----------------------------------------------------------------------------------


def create_provider(
    session: Session, *, name: str, kind: str, base_url: str, api_key: str | None
) -> LlmProvider:
    """New provider. A blank key means no key in the database (`deepseek` may use the env one)."""
    name = _clean(name, "название провайдера")
    if kind not in LLM_PROVIDER_KINDS:
        raise LLMSetupError("Неизвестный вид провайдера.")
    url = validate_base_url(base_url)
    key = (api_key or "").strip()
    enc = _encrypt_key(_clean_key(key)) if key else None
    if session.scalar(select(LlmProvider.id).where(LlmProvider.name == name)) is not None:
        raise LLMSetupError("Провайдер с таким названием уже есть.")
    provider = LlmProvider(name=name, kind=kind, base_url=url, api_key_enc=enc)
    session.add(provider)
    session.flush()
    return provider


def update_provider(session: Session, provider_id: int, *, name: str, base_url: str) -> LlmProvider:
    """Rename / change the address. A new address erases the key (it must not go to a new host)."""
    provider = _provider(session, provider_id)
    name = _clean(name, "название провайдера")
    url = validate_base_url(base_url)
    taken = session.scalar(
        select(LlmProvider.id).where(LlmProvider.name == name, LlmProvider.id != provider.id)
    )
    if taken is not None:
        raise LLMSetupError("Провайдер с таким названием уже есть.")
    provider.name = name
    if url != provider.base_url:
        provider.base_url = url
        provider.api_key_enc = None
    _touch(provider)
    session.flush()
    return provider


def set_provider_key(session: Session, provider_id: int, api_key: str | None) -> LlmProvider:
    provider = _provider(session, provider_id)
    provider.api_key_enc = _encrypt_key(_clean_key(api_key))
    _touch(provider)
    session.flush()
    return provider


def set_provider_enabled(session: Session, provider_id: int, enabled: bool) -> LlmProvider:
    provider = _provider(session, provider_id)
    if not enabled:
        models = session.scalars(select(LlmModel).where(LlmModel.provider_id == provider.id))
        for model in models:
            _forbid_if_assigned(session, model)
    provider.is_enabled = bool(enabled)
    _touch(provider)
    session.flush()
    return provider


def delete_provider(session: Session, provider_id: int) -> None:
    provider = _provider(session, provider_id)
    has_models = session.scalar(
        select(LlmModel.id).where(LlmModel.provider_id == provider.id).limit(1)
    )
    if has_models is not None:
        raise LLMSetupError(f"У провайдера «{provider.name}» есть модели: сначала удалите их.")
    session.delete(provider)
    session.flush()


def set_provider_check(session: Session, provider_id: int, text: str, now: datetime) -> LlmProvider:
    """Remember the result of the last check ("Проверить" button)."""
    provider = _provider(session, provider_id)
    provider.last_check_at = now
    provider.last_check_result = (text or "")[:MAX_CHECK_TEXT]
    _touch(provider)
    session.flush()
    return provider


# --- models --------------------------------------------------------------------------------------


def create_model(
    session: Session,
    *,
    provider_id: int,
    model_name: str,
    label: str,
    prices: dict,
    peak_hours: list,
    json_mode: bool,
    max_output_tokens: int | None,
    note: str | None,
) -> LlmModel:
    provider = _provider(session, provider_id)
    model_name = _clean(model_name, "имя модели")
    label = _clean(label, "название")
    note_text = _clean(note, "примечание", MAX_NOTE, required=False)
    clean_prices = _check_prices(prices)
    clean_peaks = _check_peak_hours(peak_hours)
    clean_max = _check_max_tokens(max_output_tokens)
    taken = session.scalar(
        select(LlmModel.id).where(
            LlmModel.provider_id == provider.id, LlmModel.model_name == model_name
        )
    )
    if taken is not None:
        raise LLMSetupError("У этого провайдера уже есть модель с таким именем.")
    model = LlmModel(
        provider_id=provider.id,
        model_name=model_name,
        label=label,
        prices=clean_prices,
        peak_hours_utc=clean_peaks,
        json_mode=bool(json_mode),
        max_output_tokens=clean_max,
        note=note_text or None,
    )
    session.add(model)
    session.flush()
    return model


def update_model(
    session: Session,
    model_id: int,
    *,
    label: str,
    prices: dict,
    peak_hours: list,
    json_mode: bool,
    max_output_tokens: int | None,
    note: str | None,
) -> LlmModel:
    """Change the model's settings. `model_name` and the provider stay: history is kept by name."""
    model = _model(session, model_id)
    model.label = _clean(label, "название")
    model.prices = _check_prices(prices)
    model.peak_hours_utc = _check_peak_hours(peak_hours)
    model.json_mode = bool(json_mode)
    model.max_output_tokens = _check_max_tokens(max_output_tokens)
    model.note = _clean(note, "примечание", MAX_NOTE, required=False) or None
    _touch(model)
    session.flush()
    return model


def set_model_enabled(session: Session, model_id: int, enabled: bool) -> LlmModel:
    model = _model(session, model_id)
    if not enabled:
        _forbid_if_assigned(session, model)
    model.is_enabled = bool(enabled)
    _touch(model)
    session.flush()
    return model


def delete_model(session: Session, model_id: int) -> None:
    model = _model(session, model_id)
    _forbid_if_assigned(session, model)
    used = session.scalar(select(LlmUsage.id).where(LlmUsage.model_id == model.id).limit(1))
    if used is not None:
        raise LLMSetupError(
            f"У модели «{model.label}» есть история вызовов: выключите её, а не удаляйте."
        )
    session.delete(model)
    session.flush()


# --- routes --------------------------------------------------------------------------------------


def save_routes(session: Session, routes: dict) -> dict[str, int | None]:
    """Save the assignment: `default` is required, others may be None; models must be enabled."""
    unknown = [key for key in routes if key not in ROUTE_KEYS]
    if unknown:
        raise LLMSetupError("Неизвестная задача в назначениях.")
    clean: dict[str, int | None] = {}
    for key in ROUTE_KEYS:
        value = routes.get(key)
        if value is None:
            if key == "default":
                raise LLMSetupError("Назначьте модель по умолчанию.")
            clean[key] = None
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            raise LLMSetupError(f"Задача «{ROUTE_LABELS[key]}»: неверная модель.")
        model = session.get(LlmModel, value)
        if model is None:
            raise LLMSetupError(f"Задача «{ROUTE_LABELS[key]}»: модель не найдена.")
        if not model.is_enabled:
            raise LLMSetupError(f"Задача «{ROUTE_LABELS[key]}»: модель «{model.label}» выключена.")
        clean[key] = value
    set_setting(session, ROUTES_KEY, clean)
    session.flush()
    return clean
