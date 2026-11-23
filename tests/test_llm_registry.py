from datetime import UTC, datetime

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from core.config import get_settings
from core.db.models import LlmModel, LlmProvider, LlmUsage
from core.db.settings import get_setting, set_setting
from core.llm_gateway import LLMError, LLMSetupError, resolve_model
from core.llm_gateway import registry as reg
from core.secrets_box import encrypt

PRICES = {"input": 1.0, "input_cached": 0.1, "output": 2.0, "peak_multiplier": 1}
KEY = "sk-very-secret-key-123"


def env_settings(deepseek_key: str | None = None):
    return get_settings().model_copy(
        update={"deepseek_api_key": SecretStr(deepseek_key) if deepseek_key else None}
    )


def seed_model_id(db) -> int:
    return get_setting(db, "llm_routes")["default"]


def new_provider(
    db, *, name="Other", kind="openai_compat", url="https://api.example.com/v1", key=KEY
):
    return reg.create_provider(db, name=name, kind=kind, base_url=url, api_key=key)


def new_model(db, provider, name="m1", label="Model 1", **over):
    args = {
        "provider_id": provider.id,
        "model_name": name,
        "label": label,
        "prices": PRICES,
        "peak_hours": [],
        "json_mode": True,
        "max_output_tokens": None,
        "note": None,
    }
    args.update(over)
    return reg.create_model(db, **args)


def route(db, **over):
    routes = dict.fromkeys(reg.ROUTE_KEYS)
    routes["default"] = seed_model_id(db)
    routes.update(over)
    return routes


# --- resolve_model / routes ----------------------------------------------------------------------


def test_resolve_default_for_unrouted_and_ping(db):
    default_id = seed_model_id(db)
    for purpose in ("ping", "unknown_purpose", "extraction", "digest"):
        resolved = resolve_model(db, purpose)
        assert resolved.model_id == default_id
        assert resolved.model_name == "deepseek-flash"
        assert resolved.provider_kind == "deepseek"
        assert resolved.prices["output"] > 0
        assert isinstance(resolved.peak_hours, list)


def test_resolve_route_by_purpose_and_trial(db):
    other = new_model(db, new_provider(db))
    reg.save_routes(db, route(db, extraction=other.id, metric_run=other.id))
    assert resolve_model(db, "extraction").model_id == other.id
    assert resolve_model(db, "extraction_trial").model_id == other.id
    assert resolve_model(db, "metric_trial").model_id == other.id
    # null route -> default
    assert resolve_model(db, "digest").model_id == seed_model_id(db)
    assert reg.route_key("draft_trial") == "draft"
    assert reg.route_key("whatever") == "default"
    assert reg.routed_model_id(db, "extraction") == other.id
    assert reg.routed_model_id(db, "digest") == seed_model_id(db)


def test_resolve_explicit_model_id_wins(db):
    other = new_model(db, new_provider(db))
    assert resolve_model(db, "extraction", model_id=other.id).model_id == other.id


def test_resolve_errors(db):
    with pytest.raises(LLMError, match="не найдена"):
        resolve_model(db, "extraction", model_id=999999)
    provider = new_provider(db)
    model = new_model(db, provider, label="Off model")
    model.is_enabled = False
    db.flush()
    with pytest.raises(LLMError, match="Off model"):
        resolve_model(db, "extraction", model_id=model.id)
    model.is_enabled = True
    provider.is_enabled = False
    db.flush()
    with pytest.raises(LLMError, match="Other"):
        resolve_model(db, "extraction", model_id=model.id)


def test_llm_routes_defaults_when_setting_missing_or_damaged(db):
    set_setting(db, "llm_routes", "garbage")
    routes = reg.llm_routes(db)
    assert list(routes) == list(reg.ROUTE_KEYS)
    assert all(v is None for v in routes.values())
    with pytest.raises(LLMError):
        resolve_model(db, "extraction")


# --- keys ----------------------------------------------------------------------------------------


def test_provider_api_key_from_database(db):
    provider = new_provider(db, key=KEY)
    assert provider.api_key_enc and KEY not in provider.api_key_enc
    assert reg.provider_api_key(provider, env_settings()) == KEY
    # the key in the database wins over the environment one
    deepseek = new_provider(db, name="DS2", kind="deepseek", url="https://x.example.com", key=KEY)
    assert reg.provider_api_key(deepseek, env_settings("env-key")) == KEY


def test_provider_api_key_environment_fallback_only_for_deepseek(db):
    deepseek = new_provider(db, name="DS2", kind="deepseek", url="https://x.example.com", key=None)
    assert reg.provider_api_key(deepseek, env_settings("env-key")) == "env-key"
    assert reg.provider_api_key(deepseek, env_settings()) is None
    compat = new_provider(db, key=None)
    assert reg.provider_api_key(compat, env_settings("env-key")) is None


def test_provider_api_key_unreadable_ciphertext_is_none(db):
    provider = new_provider(db, name="DS2", kind="deepseek", url="https://x.example.com")
    provider.api_key_enc = "not-a-fernet-token"
    # no fallback to the environment: the author must enter the key again
    assert reg.provider_api_key(provider, env_settings("env-key")) is None


def test_model_ready_reasons(db):
    settings = env_settings()
    provider = new_provider(db, key=None)
    model = new_model(db, provider, label="Ready model")
    assert "нет ключа" in reg.model_ready(db, model.id, settings)
    reg.set_provider_key(db, provider.id, KEY)
    assert reg.model_ready(db, model.id, settings) is None
    provider.api_key_enc = "broken"
    assert "не читается" in reg.model_ready(db, model.id, settings)
    provider.api_key_enc = encrypt(KEY)
    reg.set_model_enabled(db, model.id, False)
    assert "выключена" in reg.model_ready(db, model.id, settings)
    reg.set_model_enabled(db, model.id, True)
    reg.set_provider_enabled(db, provider.id, False)
    assert "Other" in reg.model_ready(db, model.id, settings)
    assert "не найдена" in reg.model_ready(db, 999999, settings)


def test_model_ready_seed_uses_environment_key(db):
    default_id = seed_model_id(db)
    assert reg.model_ready(db, default_id, env_settings("env-key")) is None
    assert "нет ключа" in reg.model_ready(db, default_id, env_settings())


def test_provider_secrets_returns_keys_and_skips_unreadable(db):
    good = new_provider(db, name="Good", key=KEY)
    bad = new_provider(db, name="Bad", key="other-key-value")
    bad.api_key_enc = "broken"
    new_provider(db, name="NoKey", key=None)
    db.flush()
    secrets = reg.provider_secrets(db)
    assert KEY in secrets
    assert "other-key-value" not in secrets
    assert "broken" not in secrets
    assert good.id != bad.id


# --- validate_base_url ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://api.openai.com/v1",
        "  https://api.deepseek.com  ",
        "http://localhost:11434/v1",
        "http://127.0.0.1",
        "http://host.docker.internal",
        "http://host.docker.internal:11434/v1",
    ],
)
def test_validate_base_url_ok(url):
    assert reg.validate_base_url(url) == url.strip()


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "http://10.0.0.5:11434",
        "ftp://example.com",
        "https://user:pass@example.com",
        "https://user@example.com",
        "https://",
        "example.com",
        "",
        "   ",
        None,
        "https://example.com/" + "a" * 300,
        "https://example.com:notaport",
    ],
)
def test_validate_base_url_rejects(url):
    with pytest.raises(LLMSetupError) as err:
        reg.validate_base_url(url)
    assert "pass" not in str(err.value)


# --- providers -----------------------------------------------------------------------------------


def test_create_provider_validation(db):
    with pytest.raises(LLMSetupError, match="название"):
        new_provider(db, name="  ")
    with pytest.raises(LLMSetupError, match="слишком длинное"):
        new_provider(db, name="x" * 201)
    with pytest.raises(LLMSetupError, match="вид"):
        new_provider(db, kind="anthropic")
    with pytest.raises(LLMSetupError, match="слишком длинный"):
        new_provider(db, key="k" * 501)
    new_provider(db, name="Dup")
    with pytest.raises(LLMSetupError, match="уже есть"):
        new_provider(db, name="Dup")
    with pytest.raises(LLMSetupError, match="уже есть"):
        new_provider(db, name="DeepSeek")


def test_create_provider_without_key(db):
    provider = new_provider(db, key="   ")
    assert provider.api_key_enc is None
    assert provider.is_enabled is True


def test_update_provider_base_url_change_erases_key(db):
    provider = new_provider(db)
    assert provider.api_key_enc
    reg.update_provider(db, provider.id, name="Renamed", base_url="https://other.example.com/v1")
    assert provider.name == "Renamed"
    assert provider.base_url == "https://other.example.com/v1"
    assert provider.api_key_enc is None


def test_update_provider_same_base_url_keeps_key(db):
    provider = new_provider(db)
    enc = provider.api_key_enc
    reg.update_provider(db, provider.id, name="Renamed", base_url=provider.base_url)
    assert provider.name == "Renamed"
    assert provider.api_key_enc == enc
    other = new_provider(db, name="Second")
    with pytest.raises(LLMSetupError, match="уже есть"):
        reg.update_provider(db, other.id, name="Renamed", base_url=other.base_url)


def test_updated_at_changes_on_every_change(db):
    provider = new_provider(db)
    model = new_model(db, provider)
    stamps = [provider.updated_at]
    reg.set_provider_key(db, provider.id, "another-key")
    stamps.append(provider.updated_at)
    reg.update_provider(db, provider.id, name="N2", base_url=provider.base_url)
    stamps.append(provider.updated_at)
    reg.set_provider_enabled(db, provider.id, False)
    stamps.append(provider.updated_at)
    reg.set_provider_check(db, provider.id, "ok", datetime.now(UTC))
    stamps.append(provider.updated_at)
    assert all(a < b for a, b in zip(stamps, stamps[1:], strict=False))
    assert provider.last_check_result == "ok"
    assert provider.last_check_at is not None

    model_stamps = [model.updated_at]
    reg.set_model_enabled(db, model.id, False)
    model_stamps.append(model.updated_at)
    reg.update_model(
        db,
        model.id,
        label="L2",
        prices=PRICES,
        peak_hours=[[1, 4]],
        json_mode=False,
        max_output_tokens=100,
        note="n",
    )
    model_stamps.append(model.updated_at)
    assert all(a < b for a, b in zip(model_stamps, model_stamps[1:], strict=False))


def test_set_provider_key_validation(db):
    provider = new_provider(db)
    with pytest.raises(LLMSetupError, match="ключ"):
        reg.set_provider_key(db, provider.id, "   ")
    with pytest.raises(LLMSetupError, match="слишком длинный"):
        reg.set_provider_key(db, provider.id, "k" * 501)
    with pytest.raises(LLMSetupError, match="не найден"):
        reg.set_provider_key(db, 999999, "abc")
    reg.set_provider_key(db, provider.id, "  new-key  ")
    assert reg.provider_api_key(provider, env_settings()) == "new-key"


def test_delete_provider(db):
    free = new_provider(db, name="Free")
    reg.delete_provider(db, free.id)
    assert db.get(LlmProvider, free.id) is None
    busy = new_provider(db, name="Busy")
    new_model(db, busy)
    with pytest.raises(LLMSetupError, match="Busy"):
        reg.delete_provider(db, busy.id)


def test_cannot_disable_provider_of_assigned_model(db):
    default_provider = db.scalars(select(LlmProvider).where(LlmProvider.name == "DeepSeek")).one()
    with pytest.raises(LLMSetupError) as err:
        reg.set_provider_enabled(db, default_provider.id, False)
    assert "назначена на задачу «По умолчанию»" in str(err.value)
    assert default_provider.is_enabled is True
    provider = new_provider(db)
    model = new_model(db, provider, label="Digest model")
    reg.save_routes(db, route(db, digest=model.id))
    with pytest.raises(LLMSetupError, match="«Digest model» назначена на задачу «Сводка»"):
        reg.set_provider_enabled(db, provider.id, False)
    reg.save_routes(db, route(db))
    reg.set_provider_enabled(db, provider.id, False)
    assert provider.is_enabled is False


# --- models --------------------------------------------------------------------------------------


def test_create_model_validation(db):
    provider = new_provider(db)
    model = new_model(db, provider, note="  hello ")
    assert model.note == "hello"
    assert model.prices == PRICES
    with pytest.raises(LLMSetupError, match="уже есть модель"):
        new_model(db, provider)
    with pytest.raises(LLMSetupError, match="имя модели"):
        new_model(db, provider, name=" ")
    with pytest.raises(LLMSetupError, match="название"):
        new_model(db, provider, name="m2", label="")
    with pytest.raises(LLMSetupError, match="римечание"):
        new_model(db, provider, name="m3", note="x" * 1001)
    with pytest.raises(LLMSetupError, match="Цены"):
        new_model(db, provider, name="m4", prices={"input": 1})
    with pytest.raises(LLMSetupError, match="Цены"):
        new_model(db, provider, name="m5", prices={**PRICES, "output": -1})
    with pytest.raises(LLMSetupError, match="Цены"):
        new_model(db, provider, name="m6", prices={**PRICES, "peak_multiplier": 0.5})
    with pytest.raises(LLMSetupError, match="Часы пик"):
        new_model(db, provider, name="m7", peak_hours=[[1, 30]])
    with pytest.raises(LLMSetupError, match="Лимит ответа"):
        new_model(db, provider, name="m8", max_output_tokens=0)
    with pytest.raises(LLMSetupError, match="не найден"):
        new_model(db, provider, name="m9", provider_id=999999)


def test_resolved_model_carries_model_settings(db):
    provider = new_provider(db)
    model = new_model(
        db, provider, peak_hours=[[1, 4], [6, 10]], json_mode=False, max_output_tokens=1234
    )
    resolved = resolve_model(db, "extraction", model_id=model.id)
    assert resolved.peak_hours == [[1, 4], [6, 10]]
    assert resolved.json_mode is False
    assert resolved.max_output_tokens == 1234
    assert resolved.provider_id == provider.id
    assert resolved.base_url == provider.base_url
    assert resolved.provider_updated_at == provider.updated_at


def test_cannot_disable_or_delete_assigned_model(db):
    default_id = seed_model_id(db)
    with pytest.raises(LLMSetupError, match="назначена на задачу «По умолчанию»"):
        reg.set_model_enabled(db, default_id, False)
    with pytest.raises(LLMSetupError, match="Сначала назначьте другую модель"):
        reg.delete_model(db, default_id)
    other = new_model(db, new_provider(db), label="Extractor")
    reg.save_routes(db, route(db, extraction=other.id))
    with pytest.raises(LLMSetupError, match="«Extractor» назначена на задачу «Извлечение»"):
        reg.set_model_enabled(db, other.id, False)
    with pytest.raises(LLMSetupError, match="«Извлечение»"):
        reg.delete_model(db, other.id)
    assert db.get(LlmModel, other.id).is_enabled is True
    reg.save_routes(db, route(db))
    reg.set_model_enabled(db, other.id, False)
    assert db.get(LlmModel, other.id).is_enabled is False


def test_delete_model_with_usage_is_forbidden(db):
    provider = new_provider(db)
    used = new_model(db, provider, name="used")
    free = new_model(db, provider, name="free")
    db.add(LlmUsage(purpose="extraction", priority="daily", model="used", model_id=used.id))
    db.flush()
    with pytest.raises(LLMSetupError, match="история вызовов"):
        reg.delete_model(db, used.id)
    reg.delete_model(db, free.id)
    assert db.get(LlmModel, free.id) is None
    with pytest.raises(LLMSetupError, match="не найдена"):
        reg.delete_model(db, free.id)


# --- save_routes ---------------------------------------------------------------------------------


def test_save_routes_roundtrip(db):
    other = new_model(db, new_provider(db))
    saved = reg.save_routes(db, route(db, profile=other.id))
    assert saved["profile"] == other.id
    assert reg.llm_routes(db) == saved
    assert get_setting(db, "llm_routes") == saved
    # missing keys count as null
    reg.save_routes(db, {"default": other.id})
    assert reg.llm_routes(db)["default"] == other.id
    assert reg.llm_routes(db)["profile"] is None


def test_save_routes_errors(db):
    before = get_setting(db, "llm_routes")
    off = new_model(db, new_provider(db))
    off.is_enabled = False
    db.flush()
    with pytest.raises(LLMSetupError, match="по умолчанию"):
        reg.save_routes(db, route(db, default=None))
    with pytest.raises(LLMSetupError, match="выключена"):
        reg.save_routes(db, route(db, digest=off.id))
    with pytest.raises(LLMSetupError, match="«Сводка»: модель не найдена"):
        reg.save_routes(db, route(db, digest=999999))
    with pytest.raises(LLMSetupError, match="неверная"):
        reg.save_routes(db, route(db, digest="1"))
    with pytest.raises(LLMSetupError, match="Неизвестная"):
        reg.save_routes(db, {**route(db), "bogus": None})
    assert get_setting(db, "llm_routes") == before


# --- secrets never in errors ---------------------------------------------------------------------


def test_key_is_never_in_error_texts(db):
    provider = new_provider(db, key=KEY)
    model = new_model(db, provider)
    reg.save_routes(db, route(db, extraction=model.id))
    attempts = [
        lambda: reg.set_provider_enabled(db, provider.id, False),
        lambda: reg.delete_provider(db, provider.id),
        lambda: reg.delete_model(db, model.id),
        lambda: reg.set_model_enabled(db, model.id, False),
        lambda: reg.update_provider(db, provider.id, name="", base_url=provider.base_url),
        lambda: reg.update_provider(db, provider.id, name="x", base_url=f"http://{KEY}.com"),
        lambda: reg.update_provider(db, provider.id, name="x", base_url=f"https://u:{KEY}@h.com"),
        lambda: reg.set_provider_key(db, provider.id, ""),
        lambda: reg.set_provider_key(db, provider.id, KEY * 50),
        lambda: reg.create_provider(
            db, name=provider.name, kind="openai_compat", base_url="https://a.com", api_key=KEY
        ),
        lambda: reg.create_provider(
            db, name="n", kind="bad", base_url="https://a.com", api_key=KEY
        ),
        lambda: reg.create_provider(db, name="n", kind="deepseek", base_url="ftp://a", api_key=KEY),
    ]
    for attempt in attempts:
        with pytest.raises(LLMSetupError) as err:
            attempt()
        assert KEY not in str(err.value)
    # the key sits in the table only as ciphertext
    assert KEY not in provider.api_key_enc


def test_theses_route_is_registered_and_routed(db):
    assert "theses" in reg.ROUTE_KEYS
    assert reg.ROUTE_LABELS["theses"] == "Тезисы"
    assert set(reg.ROUTE_LABELS) == set(reg.ROUTE_KEYS)
    # No own model: the task goes to `default`; with an own model, to that model.
    default_id = seed_model_id(db)
    assert resolve_model(db, "theses").model_id == default_id
    other = new_model(db, new_provider(db), name="theses-model")
    reg.save_routes(db, route(db, theses=other.id))
    assert resolve_model(db, "theses").model_id == other.id


def test_forecast_link_route_is_registered_and_routed(db):
    assert "forecast_link" in reg.ROUTE_KEYS
    assert reg.ROUTE_LABELS["forecast_link"] == "Привязка прогнозов к вопросам"
    assert set(reg.ROUTE_LABELS) == set(reg.ROUTE_KEYS)
    # No own model: the task goes to `default`; with an own model, to that model.
    default_id = seed_model_id(db)
    assert resolve_model(db, "forecast_link").model_id == default_id
    other = new_model(db, new_provider(db), name="link-model")
    reg.save_routes(db, route(db, forecast_link=other.id))
    assert resolve_model(db, "forecast_link").model_id == other.id


def test_outcome_hint_route_is_registered_and_routed(db):
    assert "outcome_hint" in reg.ROUTE_KEYS
    assert reg.ROUTE_LABELS["outcome_hint"] == "Подсказка исходов"
    assert set(reg.ROUTE_LABELS) == set(reg.ROUTE_KEYS)
    # No own model: the task goes to `default`; with an own model, to that model.
    default_id = seed_model_id(db)
    assert resolve_model(db, "outcome_hint").model_id == default_id
    other = new_model(db, new_provider(db), name="hint-model")
    reg.save_routes(db, route(db, outcome_hint=other.id))
    assert resolve_model(db, "outcome_hint").model_id == other.id


def test_channel_view_route_is_registered_and_routed(db):
    assert "channel_view" in reg.ROUTE_KEYS
    assert reg.ROUTE_LABELS["channel_view"] == "Взгляд автора"
    assert set(reg.ROUTE_LABELS) == set(reg.ROUTE_KEYS)
    # No own model: the task goes to `default`; with an own model, to that model.
    default_id = seed_model_id(db)
    assert resolve_model(db, "channel_view").model_id == default_id
    other = new_model(db, new_provider(db), name="view-model")
    reg.save_routes(db, route(db, channel_view=other.id))
    assert resolve_model(db, "channel_view").model_id == other.id
