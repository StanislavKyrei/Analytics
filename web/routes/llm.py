"""Section "Модели LLM": providers and models (this file), routes (added by a later subtask).

The page never shows an API key: only its state (set / none / unreadable / from the environment).
The key goes in through `<input type="password">` without `value` and is not sent back, not even
in the answer to an invalid form (see docs/architecture/admin-security.md).
"""

from datetime import UTC, datetime
from functools import partial
from typing import Annotated, Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core.db.models import LLM_PROVIDER_KINDS, LlmModel, LlmProvider
from core.llm_gateway import BudgetExceeded, LLMError, PeakHoursDeferred, registry
from core.llm_gateway.ping import SYSTEM as PING_SYSTEM
from core.llm_gateway.ping import USER as PING_USER
from core.llm_gateway.registry import ROUTE_KEYS, ROUTE_LABELS, LLMSetupError
from core.llm_gateway.stats import model_stats
from core.secrets_box import SecretsKeyMissing
from core.worker_status import redact
from web.deps import LlmDep, SessionDep, SettingsDep
from web.routes.settings import PRICE_FIELDS, fmt_num, parse_peak_hours, parse_prices
from web.templating import templates

LIMIT = 50  # providers and models shown; there are only a few, so there is no paging

KIND_LABELS = {"deepseek": "DeepSeek", "openai_compat": "OpenAI-совместимый"}

MESSAGES = {
    "provider_added": "Провайдер добавлен.",
    "provider_updated": "Провайдер сохранён.",
    "provider_updated_key_erased": (
        "Провайдер сохранён. Адрес изменился, поэтому ключ стёрт: введите его заново."
    ),
    "key_saved": "Ключ заменён.",
    "provider_enabled": "Провайдер включён.",
    "provider_disabled": "Провайдер выключен.",
    "provider_deleted": "Провайдер удалён.",
    "model_added": "Модель добавлена.",
    "model_updated": "Модель сохранена.",
    "model_enabled": "Модель включена.",
    "model_disabled": "Модель выключена.",
    "model_deleted": "Модель удалена.",
    "routes_saved": "Назначения сохранены.",
}

router = APIRouter()


def key_state(provider: LlmProvider, settings: Any) -> str:
    """ "set" / "none" / "unreadable" / "env" by a trial decryption; the plain key is dropped."""
    try:
        key = registry.provider_api_key(provider, settings)
    except SecretsKeyMissing:
        return "unreadable"
    if provider.api_key_enc:
        return "set" if key is not None else "unreadable"
    return "env" if key is not None else "none"


def provider_views(session: Session, settings: Any) -> tuple[list[dict[str, Any]], bool]:
    rows = list(
        session.execute(select(LlmProvider).order_by(LlmProvider.id).limit(LIMIT + 1))
        .scalars()
        .all()
    )
    views = [
        {
            "id": p.id,
            "name": p.name,
            "kind": p.kind,
            "kind_label": KIND_LABELS.get(p.kind, p.kind),
            "base_url": p.base_url,
            "key_state": key_state(p, settings),
            "is_enabled": p.is_enabled,
            "last_check_at": p.last_check_at,
            "last_check_result": p.last_check_result,
        }
        for p in rows[:LIMIT]
    ]
    return views, len(rows) > LIMIT


def _price_text(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return ""
    return fmt_num(float(value))


def _tokens_text(value: float | None) -> str:
    return "—" if value is None else f"{round(value):,}".replace(",", " ")


def model_views(session: Session) -> tuple[list[dict[str, Any]], bool]:
    """Models with prices, peak hours, the tasks they serve and the 30-day statistics."""
    rows = session.execute(
        select(LlmModel, LlmProvider.name)
        .join(LlmProvider, LlmProvider.id == LlmModel.provider_id)
        .order_by(LlmModel.id)
        .limit(LIMIT + 1)
    ).all()
    routes = registry.llm_routes(session)
    stats = model_stats(session)
    views = []
    for m, provider_name in rows[:LIMIT]:
        prices = m.prices if isinstance(m.prices, dict) else {}
        peaks = [h for h in (m.peak_hours_utc or []) if isinstance(h, list | tuple) and len(h) == 2]
        peaks_text = ", ".join(f"{a}-{b}" for a, b in peaks)
        raw = stats.get(m.id)
        views.append(
            {
                "id": m.id,
                "label": m.label,
                "model_name": m.model_name,
                "provider_name": provider_name,
                "note": m.note,
                "json_mode": m.json_mode,
                "max_output_tokens": m.max_output_tokens,
                "is_enabled": m.is_enabled,
                "peaks_text": peaks_text or "нет",
                "used_for": [ROUTE_LABELS[k] for k in ROUTE_KEYS if routes.get(k) == m.id],
                # strings of the edit form (also shown in the table)
                "fv": {
                    "label": m.label,
                    **{f"price_{key}": _price_text(prices.get(key)) for key, _ in PRICE_FIELDS},
                    "peak_hours": peaks_text,
                    "json_mode": m.json_mode,
                    "max_output_tokens": m.max_output_tokens or "",
                    "note": m.note or "",
                },
                "stats": None
                if raw is None
                else {
                    "calls": raw["calls"],
                    "ok_text": f"{round(raw['ok_share'] * 100)}%",
                    "cost": raw["cost"],
                    "avg_post_cost": raw["avg_post_cost"],
                    "avg_input_text": _tokens_text(raw["avg_input"]),
                    "avg_output_text": _tokens_text(raw["avg_output"]),
                },
            }
        )
    return views, len(rows) > LIMIT


def parse_model_fields(
    *,
    label: str,
    price_input: str,
    price_input_cached: str,
    price_output: str,
    price_peak_multiplier: str,
    peak_hours: str,
    json_mode: str,
    max_output_tokens: str,
    note: str,
) -> dict[str, Any]:
    """Form strings -> keyword arguments of `create_model`/`update_model` (without the ids)."""
    try:
        prices = parse_prices(
            {
                "input": price_input,
                "input_cached": price_input_cached,
                "output": price_output,
                "peak_multiplier": price_peak_multiplier,
            }
        )["llm_prices"]
        peaks = parse_peak_hours(peak_hours)["peak_hours_utc"]
    except ValueError as exc:
        raise LLMSetupError(str(exc)) from None
    max_text = (max_output_tokens or "").strip()
    try:
        max_tokens = int(max_text) if max_text else None
    except ValueError:
        raise LLMSetupError("Лимит ответа: целое число от 1 до 1 000 000 или пусто.") from None
    return {
        "label": label,
        "prices": prices,
        "peak_hours": peaks,
        "json_mode": bool(json_mode),
        "max_output_tokens": max_tokens,
        "note": note,
    }


def route_views(session: Session, form: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """One row per task: the chosen model id (as a string; "" - as default) and the options.

    Only enabled models are offered. After an invalid form the typed choices are shown again.
    """
    routes = registry.llm_routes(session)
    typed = (form or {}).get("routes") or {}
    options = [
        (m.id, f"{m.label} ({provider_name})")
        for m, provider_name in session.execute(
            select(LlmModel, LlmProvider.name)
            .join(LlmProvider, LlmProvider.id == LlmModel.provider_id)
            .where(LlmModel.is_enabled.is_(True))
            .order_by(LlmModel.id)
        ).all()
    ]
    views = []
    for key in ROUTE_KEYS:
        chosen = typed[key] if key in typed else ("" if routes[key] is None else str(routes[key]))
        views.append(
            {
                "key": key,
                "label": ROUTE_LABELS[key],
                "chosen": chosen,
                "options": options,
                "is_default": key == "default",
            }
        )
    return views


def model_choices(session: Session, purpose: str) -> tuple[list[tuple[int, str]], int | None]:
    """Models for the "Модель" select of a trial run: `([(id, label)], selected_id)`.

    Only enabled models of enabled providers; the selected one is the model assigned to the
    task (`purpose` is a working or a `*_trial` purpose), as the gateway would pick it.
    """
    rows = session.execute(
        select(LlmModel.id, LlmModel.label)
        .join(LlmProvider, LlmProvider.id == LlmModel.provider_id)
        .where(LlmModel.is_enabled.is_(True), LlmProvider.is_enabled.is_(True))
        .order_by(LlmModel.id)
    ).all()
    return [(row.id, row.label) for row in rows], registry.routed_model_id(session, purpose)


def parse_model_id(raw: int | str | None) -> int | None:
    """Form value of the model select -> id; empty or missing means "not set" (None)."""
    if raw is None or isinstance(raw, int):
        return raw
    text = raw.strip()
    if not text:
        return None
    if not text.isdigit() or len(text) > 9:
        raise LLMError("Неверная модель.")
    return int(text)


def trial_llm(
    session: Session, llm: Any, model_id: int | str | None, purpose: str = "default"
) -> tuple[Any, registry.ResolvedModel]:
    """The caller of a trial run and the model it will use.

    Without `model_id` the caller is returned as is (the gateway picks the model of `purpose`);
    with it the model is checked here (`LLMError` in Russian if missing or disabled) and the
    caller gets `model_id`. The resolved model is for the "Модель: ..." line of the result.
    """
    chosen = parse_model_id(model_id)
    resolved = registry.resolve_model(session, purpose, chosen)
    if chosen is None:
        return llm, resolved
    return partial(llm, model_id=chosen), resolved


def _context(
    session: Session,
    settings: Any,
    *,
    message: str | None = None,
    error: str | None = None,
    form: dict[str, Any] | None = None,
    part: str = "providers",
) -> dict[str, Any]:
    """`message` and `error` belong to the part that was changed (`part`), not to the others."""
    providers, more = provider_views(session, settings)
    models, models_more = model_views(session)
    own = part == "providers"
    return {
        "routes": route_views(session, form),
        "route_message": message if part == "routes" else None,
        "route_error": error if part == "routes" else None,
        "providers": providers,
        "providers_more": more,
        "provider_limit": LIMIT,
        "kinds": [(k, KIND_LABELS.get(k, k)) for k in LLM_PROVIDER_KINDS],
        "models": models,
        "models_more": models_more,
        "model_limit": LIMIT,
        "provider_choices": [(p["id"], p["name"]) for p in providers],
        "form": form or {},  # what the author typed (never a key), to refill the form
        "message": message if own else None,
        "error": error if own else None,
        "model_message": message if part == "models" else None,
        "model_error": error if part == "models" else None,
    }


def _respond(
    request: Request,
    session: Session,
    settings: Any,
    *,
    message: str | None = None,
    error: str | None = None,
    form: dict[str, Any] | None = None,
    status: int = 200,
    part: str = "providers",
) -> Response:
    """HTMX gets the part that was changed, a plain form gets the whole page (with the status)."""
    context = _context(session, settings, message=message, error=error, form=form, part=part)
    name = f"_llm_{part}.html" if request.headers.get("HX-Request") else "llm.html"
    return templates.TemplateResponse(request, name, context, status_code=status)


def _run(
    request: Request,
    session: Session,
    settings: Any,
    action,
    message: str,
    form: dict[str, Any] | None = None,
    part: str = "providers",
) -> Response:
    """Run the change and commit; a setup error rolls back and answers 400 with the typed input."""
    try:
        result = action()
        session.commit()
    except (LLMSetupError, IntegrityError) as exc:
        session.rollback()
        text = str(exc) if isinstance(exc, LLMSetupError) else "Такая запись уже есть."
        return _respond(request, session, settings, error=text, form=form, status=400, part=part)
    if isinstance(result, str):  # the action may choose a more precise notice
        message = MESSAGES[result]
    if request.headers.get("HX-Request"):
        return _respond(request, session, settings, message=message, part=part)
    return RedirectResponse("/llm", status_code=303)


@router.get("/llm")
def llm_page(request: Request, session: SessionDep, settings: SettingsDep):
    return templates.TemplateResponse(request, "llm.html", _context(session, settings))


@router.post("/llm/providers")
def provider_create(
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    name: Annotated[str, Form()] = "",
    kind: Annotated[str, Form()] = "",
    base_url: Annotated[str, Form()] = "",
    api_key: Annotated[str, Form()] = "",
):
    form = {"add": True, "name": name, "kind": kind, "base_url": base_url}  # never the key

    def action():
        # Only `deepseek` may go without a key (DEEPSEEK_API_KEY); the SDK needs a non-empty key.
        if kind != "deepseek" and not api_key.strip():
            raise LLMSetupError("Укажите ключ API.")
        return registry.create_provider(
            session, name=name, kind=kind, base_url=base_url, api_key=api_key
        )

    return _run(request, session, settings, action, MESSAGES["provider_added"], form)


@router.post("/llm/providers/{provider_id}")
def provider_update(
    request: Request,
    provider_id: int,
    session: SessionDep,
    settings: SettingsDep,
    name: Annotated[str, Form()] = "",
    base_url: Annotated[str, Form()] = "",
):
    def action() -> str:
        provider = session.get(LlmProvider, provider_id)
        had_key = bool(provider and provider.api_key_enc)
        registry.update_provider(session, provider_id, name=name, base_url=base_url)
        erased = had_key and session.get(LlmProvider, provider_id).api_key_enc is None
        return "provider_updated_key_erased" if erased else "provider_updated"

    return _run(
        request,
        session,
        settings,
        action,
        MESSAGES["provider_updated"],
        {"id": provider_id, "name": name, "base_url": base_url},
    )


@router.post("/llm/providers/{provider_id}/key")
def provider_key(
    request: Request,
    provider_id: int,
    session: SessionDep,
    settings: SettingsDep,
    api_key: Annotated[str, Form()] = "",
):
    return _run(
        request,
        session,
        settings,
        lambda: registry.set_provider_key(session, provider_id, api_key),
        MESSAGES["key_saved"],
    )


@router.post("/llm/providers/{provider_id}/enable")
def provider_enable(request: Request, provider_id: int, session: SessionDep, settings: SettingsDep):
    return _run(
        request,
        session,
        settings,
        lambda: registry.set_provider_enabled(session, provider_id, True),
        MESSAGES["provider_enabled"],
    )


@router.post("/llm/providers/{provider_id}/disable")
def provider_disable(
    request: Request, provider_id: int, session: SessionDep, settings: SettingsDep
):
    return _run(
        request,
        session,
        settings,
        lambda: registry.set_provider_enabled(session, provider_id, False),
        MESSAGES["provider_disabled"],
    )


@router.post("/llm/providers/{provider_id}/delete")
def provider_delete(request: Request, provider_id: int, session: SessionDep, settings: SettingsDep):
    return _run(
        request,
        session,
        settings,
        lambda: registry.delete_provider(session, provider_id),
        MESSAGES["provider_deleted"],
    )


# --- models --------------------------------------------------------------------------------------


def _model_form(**fields: str) -> dict[str, Any]:
    """What the author typed, to refill the form (the checkbox as a bool)."""
    return {**fields, "json_mode": bool(fields["json_mode"])}


@router.post("/llm/models")
def model_create(
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    provider_id: Annotated[int, Form()] = 0,
    model_name: Annotated[str, Form()] = "",
    label: Annotated[str, Form()] = "",
    price_input: Annotated[str, Form()] = "",
    price_input_cached: Annotated[str, Form()] = "",
    price_output: Annotated[str, Form()] = "",
    price_peak_multiplier: Annotated[str, Form()] = "",
    peak_hours: Annotated[str, Form()] = "",
    json_mode: Annotated[str, Form()] = "",
    max_output_tokens: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
):
    fields = {
        "label": label,
        "price_input": price_input,
        "price_input_cached": price_input_cached,
        "price_output": price_output,
        "price_peak_multiplier": price_peak_multiplier,
        "peak_hours": peak_hours,
        "json_mode": json_mode,
        "max_output_tokens": max_output_tokens,
        "note": note,
    }
    form = {"madd": True, "provider_id": provider_id, "model_name": model_name}
    form |= _model_form(**fields)

    def action():
        return registry.create_model(
            session, provider_id=provider_id, model_name=model_name, **parse_model_fields(**fields)
        )

    return _run(request, session, settings, action, MESSAGES["model_added"], form, part="models")


@router.post("/llm/models/{model_id}")
def model_update(
    request: Request,
    model_id: int,
    session: SessionDep,
    settings: SettingsDep,
    label: Annotated[str, Form()] = "",
    price_input: Annotated[str, Form()] = "",
    price_input_cached: Annotated[str, Form()] = "",
    price_output: Annotated[str, Form()] = "",
    price_peak_multiplier: Annotated[str, Form()] = "",
    peak_hours: Annotated[str, Form()] = "",
    json_mode: Annotated[str, Form()] = "",
    max_output_tokens: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
):
    fields = {
        "label": label,
        "price_input": price_input,
        "price_input_cached": price_input_cached,
        "price_output": price_output,
        "price_peak_multiplier": price_peak_multiplier,
        "peak_hours": peak_hours,
        "json_mode": json_mode,
        "max_output_tokens": max_output_tokens,
        "note": note,
    }
    form = {"mid": model_id} | _model_form(**fields)

    def action():
        return registry.update_model(session, model_id, **parse_model_fields(**fields))

    return _run(request, session, settings, action, MESSAGES["model_updated"], form, part="models")


@router.post("/llm/models/{model_id}/enable")
def model_enable(request: Request, model_id: int, session: SessionDep, settings: SettingsDep):
    return _run(
        request,
        session,
        settings,
        lambda: registry.set_model_enabled(session, model_id, True),
        MESSAGES["model_enabled"],
        part="models",
    )


@router.post("/llm/models/{model_id}/disable")
def model_disable(request: Request, model_id: int, session: SessionDep, settings: SettingsDep):
    return _run(
        request,
        session,
        settings,
        lambda: registry.set_model_enabled(session, model_id, False),
        MESSAGES["model_disabled"],
        part="models",
    )


@router.post("/llm/models/{model_id}/delete")
def model_delete(request: Request, model_id: int, session: SessionDep, settings: SettingsDep):
    return _run(
        request,
        session,
        settings,
        lambda: registry.delete_model(session, model_id),
        MESSAGES["model_deleted"],
        part="models",
    )


@router.post("/llm/models/{model_id}/check")
def model_check(
    request: Request,
    model_id: int,
    session: SessionDep,
    settings: SettingsDep,
    llm: LlmDep,
):
    """Paid ping of one model. The result goes to the provider's `last_check_*`.

    The LLM is called before our own changes (the gateway commits what is in the session).
    """

    def fail(text: str) -> Response:
        session.rollback()
        return _respond(request, session, settings, error=text, status=400, part="models")

    model = session.get(LlmModel, model_id)
    if model is None:
        return fail("Модель не найдена.")
    provider_id, model_name = model.provider_id, model.model_name
    try:
        result = llm(
            session,
            purpose="ping",
            priority="daily",
            system=PING_SYSTEM,
            user=PING_USER,
            json_mode=True,
            max_tokens=50,
            model_id=model_id,
        )
    except BudgetExceeded:
        return fail("Месячный лимит расходов на LLM исчерпан.")
    except PeakHoursDeferred:
        return fail("Сейчас часы пик: вызов отложен, попробуйте позже.")
    except LLMError as exc:
        session.rollback()
        text = redact(str(exc), settings, registry.provider_secrets(session))
        registry.set_provider_check(session, provider_id, text, datetime.now(UTC))
        session.commit()
        return _respond(
            request,
            session,
            settings,
            error=f"Ошибка обращения к LLM: {text}",
            status=400,
            part="models",
        )
    text = f"ок: {model_name}, ${result.cost_usd:.6f}"
    registry.set_provider_check(session, provider_id, text, datetime.now(UTC))
    session.commit()
    if request.headers.get("HX-Request"):
        return _respond(request, session, settings, message=text, part="models")
    return RedirectResponse("/llm", status_code=303)


# --- routes --------------------------------------------------------------------------------------


def _route_value(raw: str) -> int | None:
    """Select value -> model id; "" means "as default" (None)."""
    text = (raw or "").strip()
    if not text:
        return None
    if not text.isdigit() or len(text) > 9:
        raise LLMSetupError("Неверная модель в назначениях.")
    return int(text)


@router.post("/llm/routes")
def routes_save(
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    route_default: Annotated[str, Form()] = "",
    route_extraction: Annotated[str, Form()] = "",
    route_metric_run: Annotated[str, Form()] = "",
    route_digest: Annotated[str, Form()] = "",
    route_draft: Annotated[str, Form()] = "",
    route_channel_quick: Annotated[str, Form()] = "",
    route_profile: Annotated[str, Form()] = "",
):
    typed = {
        "default": route_default,
        "extraction": route_extraction,
        "metric_run": route_metric_run,
        "digest": route_digest,
        "draft": route_draft,
        "channel_quick": route_channel_quick,
        "profile": route_profile,
    }

    def action():
        return registry.save_routes(session, {key: _route_value(v) for key, v in typed.items()})

    return _run(
        request,
        session,
        settings,
        action,
        MESSAGES["routes_saved"],
        {"routes": typed},
        part="routes",
    )
