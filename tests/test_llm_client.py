from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import openai
import pytest
from sqlalchemy import select

import core.llm_gateway.client as client_module
from core.db.models import LlmUsage
from core.db.settings import set_setting
from core.llm_gateway import (
    BudgetExceeded,
    LLMAuthError,
    LLMBadResponse,
    LLMError,
    LLMRejected,
    PeakHoursDeferred,
    call_llm,
)
from core.llm_gateway import registry as reg
from core.llm_gateway.client import _strip_fence, get_client, parse_usage
from tests.test_llm_registry import env_settings, new_model, new_provider, route, seed_model_id

OFF_PEAK = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
PEAK = datetime(2026, 11, 10, 2, 0, tzinfo=UTC)


def make_response(
    content='{"a": 1}', prompt=1000, cached=400, completion=200, reasoning=0, finish_reason="stop"
):
    usage = SimpleNamespace(
        prompt_tokens=prompt,
        completion_tokens=completion,
        prompt_tokens_details=SimpleNamespace(prompt_cache_hit_tokens=cached),
        completion_tokens_details=SimpleNamespace(reasoning_tokens=reasoning),
    )
    message = SimpleNamespace(content=content)
    choice = SimpleNamespace(message=message, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], usage=usage)


class FakeClient:
    """Returns / raises the queued items one by one and records the calls."""

    def __init__(self, *items):
        self.items = list(items)
        self.calls: list[dict] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def rate_limit() -> openai.RateLimitError:
    request = httpx.Request("POST", "https://api.deepseek.com/chat/completions")
    return openai.RateLimitError("429", response=httpx.Response(429, request=request), body=None)


def server_error() -> openai.InternalServerError:
    request = httpx.Request("POST", "https://api.deepseek.com/chat/completions")
    return openai.InternalServerError(
        "503", response=httpx.Response(503, request=request), body=None
    )


def bad_request() -> openai.BadRequestError:
    request = httpx.Request("POST", "https://api.deepseek.com/chat/completions")
    return openai.BadRequestError("400", response=httpx.Response(400, request=request), body=None)


def run(db, client, **kwargs):
    params = {
        "purpose": "ping",
        "priority": "daily",
        "system": "sys JSON",
        "user": "hi",
        "client": client,
        "now": OFF_PEAK,
        "sleep": lambda s: None,
    }
    params.update(kwargs)
    return call_llm(db, **params)


def usage_rows(db):
    return list(db.scalars(select(LlmUsage).order_by(LlmUsage.id)))


def test_thinking_disabled_by_default(db):
    client = FakeClient(make_response())
    run(db, client)
    call = client.calls[0]
    assert call["extra_body"] == {"thinking": {"type": "disabled"}}
    assert call["response_format"] == {"type": "json_object"}
    assert call["model"] == "deepseek-flash"
    assert [m["role"] for m in call["messages"]] == ["system", "user"]


def test_thinking_enabled_explicitly(db):
    client = FakeClient(make_response())
    run(db, client, thinking=True)
    assert client.calls[0]["extra_body"] == {"thinking": {"type": "enabled"}}


@pytest.mark.parametrize(
    ("purpose", "expected"),
    [
        ("extraction", 16000),
        ("extraction_trial", 16000),
        ("draft", 4000),
        ("metric_trial", 4000),
        ("theses", 8000),
        ("forecast_link", 8000),
        ("outcome_hint", 2000),
        ("ping", 50),
        ("something_new", 8000),
    ],
)
def test_max_tokens_by_purpose(db, purpose, expected):
    client = FakeClient(make_response())
    run(db, client, purpose=purpose)
    assert client.calls[0]["max_tokens"] == expected


def test_theses_has_its_own_max_tokens_entry():
    assert client_module.MAX_TOKENS["theses"] == 8000


def test_explicit_max_tokens_wins(db):
    client = FakeClient(make_response())
    run(db, client, purpose="extraction", max_tokens=123)
    assert client.calls[0]["max_tokens"] == 123


def test_truncated_answer_is_bad_response_with_cost(db):
    client = FakeClient(make_response(content='{"a": ', finish_reason="length"))
    with pytest.raises(LLMBadResponse, match="max_tokens"):
        run(db, client, purpose="extraction")
    (row,) = usage_rows(db)
    expected = (600 * 0.15 + 400 * 0.003 + 200 * 0.60) / 1_000_000
    assert row.ok is False
    assert row.error == "truncated by max_tokens"
    assert row.cost_usd == pytest.approx(expected)
    assert row.output_tokens == 200


def test_truncated_valid_json_is_still_bad_response(db):
    client = FakeClient(make_response(content='{"a": 1}', finish_reason="length"))
    with pytest.raises(LLMBadResponse, match="обрезан"):
        run(db, client)
    (row,) = usage_rows(db)
    assert row.ok is False


def test_text_mode_has_no_response_format(db):
    client = FakeClient(make_response(content="plain text"))
    result = run(db, client, json_mode=False)
    assert "response_format" not in client.calls[0]
    assert result.text == "plain text"
    assert result.data is None


def test_cost_usage_and_record(db):
    client = FakeClient(make_response())
    result = run(db, client, purpose="extraction", items=5)
    expected = (600 * 0.15 + 400 * 0.003 + 200 * 0.60) / 1_000_000
    assert result.cost_usd == pytest.approx(expected)
    assert result.data == {"a": 1}
    assert result.model == "deepseek-flash"
    assert result.usage["input_tokens"] == 600
    assert result.usage["cached_tokens"] == 400
    (row,) = usage_rows(db)
    assert row.purpose == "extraction"
    assert row.priority == "daily"
    assert row.model == "deepseek-flash"
    assert (row.input_tokens, row.cached_tokens, row.output_tokens) == (600, 400, 200)
    assert row.cost_usd == pytest.approx(expected)
    assert row.ok is True and row.is_peak is False and row.error is None
    assert row.items == 5
    assert row.ts == OFF_PEAK


def test_peak_multiplier_applied(db):
    client = FakeClient(make_response())
    result = run(db, client, now=PEAK)
    expected = 2 * (600 * 0.15 + 400 * 0.003 + 200 * 0.60) / 1_000_000
    assert result.cost_usd == pytest.approx(expected)
    assert usage_rows(db)[0].is_peak is True


def test_parse_usage_top_level_cache_hit_fallback():
    usage = SimpleNamespace(prompt_tokens=100, completion_tokens=10, prompt_cache_hit_tokens=30)
    tokens = parse_usage(usage)
    assert tokens["input_tokens"] == 70
    assert tokens["cached_tokens"] == 30
    assert tokens["output_tokens"] == 10
    assert tokens["reasoning_tokens"] == 0


def test_parse_usage_details_and_reasoning():
    tokens = parse_usage(make_response(reasoning=50).usage)
    assert tokens == {
        "input_tokens": 600,
        "cached_tokens": 400,
        "output_tokens": 200,
        "reasoning_tokens": 50,
    }


def test_parse_usage_missing():
    assert parse_usage(None)["input_tokens"] == 0


def test_retry_then_success_on_third_attempt(db):
    client = FakeClient(rate_limit(), server_error(), make_response())
    pauses: list[float] = []
    result = run(db, client, sleep=pauses.append)
    assert result.data == {"a": 1}
    assert len(client.calls) == 3
    assert pauses == [2, 5]
    assert len(usage_rows(db)) == 1


def test_connection_error_is_retried(db):
    request = httpx.Request("POST", "https://api.deepseek.com/chat/completions")
    client = FakeClient(openai.APITimeoutError(request=request), make_response())
    run(db, client)
    assert len(client.calls) == 2


def test_retries_exhausted_records_failure(db):
    client = FakeClient(rate_limit(), rate_limit(), server_error())
    pauses: list[float] = []
    with pytest.raises(LLMError):
        run(db, client, sleep=pauses.append)
    assert len(client.calls) == 3
    assert pauses == [2, 5]
    (row,) = usage_rows(db)
    assert row.ok is False
    assert "InternalServerError" in row.error
    assert row.cost_usd == 0


def test_non_retryable_error_fails_at_once(db):
    client = FakeClient(bad_request(), make_response())
    with pytest.raises(LLMError):
        run(db, client)
    assert len(client.calls) == 1
    assert usage_rows(db)[0].ok is False


def test_invalid_json_raises_bad_response_and_records_usage(db):
    client = FakeClient(make_response(content="not json"))
    with pytest.raises(LLMBadResponse):
        run(db, client)
    (row,) = usage_rows(db)
    assert row.ok is False
    assert "invalid JSON" in row.error
    assert row.cost_usd > 0
    assert row.input_tokens == 600


def test_json_array_is_bad_response(db):
    client = FakeClient(make_response(content="[1, 2]"))
    with pytest.raises(LLMBadResponse):
        run(db, client)


def test_empty_answer_is_bad_response(db):
    client = FakeClient(make_response(content=""))
    with pytest.raises(LLMBadResponse):
        run(db, client)


def test_errors_hierarchy():
    assert issubclass(LLMBadResponse, LLMError)
    assert issubclass(BudgetExceeded, LLMError)
    assert issubclass(PeakHoursDeferred, LLMError)


def test_budget_exceeded_without_client_call(db):
    db.add(LlmUsage(ts=OFF_PEAK, purpose="x", priority="daily", model="m", cost_usd=20.0))
    db.commit()
    client = FakeClient(make_response())
    with pytest.raises(BudgetExceeded):
        run(db, client)
    assert client.calls == []
    assert len(usage_rows(db)) == 1


def test_spending_of_previous_month_is_ignored(db):
    old = datetime(2026, 10, 31, 23, 0, tzinfo=UTC)
    db.add(LlmUsage(ts=old, purpose="x", priority="daily", model="m", cost_usd=50.0))
    db.commit()
    client = FakeClient(make_response())
    run(db, client)
    assert len(client.calls) == 1


def test_backfill_stops_at_limit_minus_reserve(db):
    db.add(LlmUsage(ts=OFF_PEAK, purpose="x", priority="daily", model="m", cost_usd=12.0))
    db.commit()
    client = FakeClient(make_response(), make_response())
    with pytest.raises(BudgetExceeded):
        run(db, client, priority="backfill")
    assert client.calls == []
    run(db, client, priority="daily")
    assert len(client.calls) == 1


def test_backfill_deferred_in_peak_hours(db):
    client = FakeClient(make_response(), make_response())
    with pytest.raises(PeakHoursDeferred):
        run(db, client, priority="backfill", now=PEAK)
    assert client.calls == []
    assert usage_rows(db) == []
    run(db, client, priority="daily", now=PEAK)
    assert len(client.calls) == 1


def test_uses_prices_of_the_model_and_budget_from_settings(db):
    model = new_model(
        db,
        new_provider(db),
        prices={"input": 1, "input_cached": 0, "output": 0, "peak_multiplier": 1},
    )
    set_setting(db, "monthly_limit_usd", 1)
    client = FakeClient(make_response(cached=0, prompt=1_000_000, completion=0))
    result = run(db, client, model_id=model.id)
    assert result.cost_usd == pytest.approx(1.0)
    with pytest.raises(BudgetExceeded):
        run(db, client, model_id=model.id)


def test_prices_in_settings_are_not_read(db):
    set_setting(
        db, "llm_prices", {"input": 1000, "input_cached": 0, "output": 0, "peak_multiplier": 1}
    )
    client = FakeClient(make_response())
    result = run(db, client)
    expected = (600 * 0.15 + 400 * 0.003 + 200 * 0.60) / 1_000_000
    assert result.cost_usd == pytest.approx(expected)


def test_no_api_key_and_no_client(db, monkeypatch):
    monkeypatch.setattr(client_module, "_clients", {})
    monkeypatch.setattr(client_module, "get_settings", lambda: env_settings(None))
    with pytest.raises(LLMError, match="нет ключа") as info:
        call_llm(db, purpose="ping", priority="daily", system="s", user="u", now=OFF_PEAK)
    assert "DeepSeek" in str(info.value)
    assert usage_rows(db) == []


def test_openai_compat_without_key_has_no_env_fallback(db, monkeypatch):
    monkeypatch.setattr(client_module, "_clients", {})
    monkeypatch.setattr(client_module, "get_settings", lambda: env_settings("sk-from-environment"))
    model = new_model(db, new_provider(db, name="Acme", key=None))
    with pytest.raises(LLMError, match="«Acme» нет ключа"):
        run(db, None, model_id=model.id)
    assert usage_rows(db) == []


def status_error(code: int, text: str) -> openai.APIStatusError:
    request = httpx.Request("POST", "https://api.deepseek.com/chat/completions")
    response = httpx.Response(code, request=request)
    return openai.APIStatusError(text, response=response, body=None)


@pytest.mark.parametrize("code", [400, 404, 409, 422])
def test_rejected_without_retries_and_with_api_text(db, code):
    client = FakeClient(status_error(code, "context too long"), make_response())
    pauses: list[float] = []
    with pytest.raises(LLMRejected) as info:
        run(db, client, sleep=pauses.append)
    assert len(client.calls) == 1
    assert pauses == []
    expected = f"Запрос отклонён провайдером «DeepSeek» (HTTP {code}): context too long"
    assert expected in str(info.value)
    (row,) = usage_rows(db)
    assert row.ok is False and row.cost_usd == 0


def test_rejected_text_is_cut_to_500_chars(db):
    client = FakeClient(status_error(400, "x" * 2000))
    with pytest.raises(LLMRejected) as info:
        run(db, client)
    assert str(info.value).count("x") == 500


@pytest.mark.parametrize("code", [401, 403])
def test_auth_error_without_retries_and_without_api_text(db, code):
    client = FakeClient(status_error(code, "bad key sk-secret123"), make_response())
    pauses: list[float] = []
    with pytest.raises(LLMAuthError) as info:
        run(db, client, sleep=pauses.append)
    assert len(client.calls) == 1
    assert pauses == []
    assert str(info.value) == f"Ключ провайдера «DeepSeek» не принят (HTTP {code})"
    assert not isinstance(info.value, LLMRejected)
    (row,) = usage_rows(db)
    assert row.ok is False
    assert "sk-secret123" not in row.error


def test_429_and_500_are_still_retried(db):
    client = FakeClient(rate_limit(), server_error(), make_response())
    pauses: list[float] = []
    run(db, client, sleep=pauses.append)
    assert len(client.calls) == 3
    assert pauses == [2, 5]


def test_new_errors_hierarchy():
    assert issubclass(LLMRejected, LLMError)
    assert issubclass(LLMAuthError, LLMError)
    assert not issubclass(LLMAuthError, LLMRejected)


# --- model choice -----------------------------------------------------------------------


def test_route_by_purpose_and_default(db):
    other = new_model(db, new_provider(db), name="route-model")
    reg.save_routes(db, route(db, extraction=other.id))
    client = FakeClient(make_response(), make_response(), make_response(), make_response())
    run(db, client, purpose="extraction")
    run(db, client, purpose="extraction_trial")
    run(db, client, purpose="digest")
    run(db, client, purpose="ping")
    assert [c["model"] for c in client.calls] == [
        "route-model",
        "route-model",
        "deepseek-flash",
        "deepseek-flash",
    ]
    rows = usage_rows(db)
    assert [r.model_id for r in rows] == [other.id, other.id] + [seed_model_id(db)] * 2


def test_explicit_model_id_beats_route(db):
    routed = new_model(db, new_provider(db), name="routed")
    explicit = new_model(db, new_provider(db, name="Other 2"), name="explicit")
    reg.save_routes(db, route(db, extraction=routed.id))
    client = FakeClient(make_response())
    result = run(db, client, purpose="extraction", model_id=explicit.id)
    assert client.calls[0]["model"] == "explicit"
    assert result.model == "explicit" and result.model_id == explicit.id


def test_disabled_model_is_error_without_call_and_record(db):
    model = new_model(db, new_provider(db))
    reg.set_model_enabled(db, model.id, False)
    client = FakeClient(make_response())
    with pytest.raises(LLMError, match="выключена"):
        run(db, client, model_id=model.id)
    assert client.calls == []
    assert usage_rows(db) == []


def test_disabled_provider_is_error_without_call_and_record(db):
    provider = new_provider(db, name="Acme")
    model = new_model(db, provider)
    reg.set_provider_enabled(db, provider.id, False)
    client = FakeClient(make_response())
    with pytest.raises(LLMError, match="«Acme»"):
        run(db, client, model_id=model.id)
    assert client.calls == []
    assert usage_rows(db) == []


def test_unknown_model_is_error(db):
    client = FakeClient(make_response())
    with pytest.raises(LLMError):
        run(db, client, model_id=999_999)
    assert client.calls == []


def test_peak_hours_and_prices_come_from_the_model(db):
    model = new_model(
        db,
        new_provider(db),
        prices={"input": 1, "input_cached": 0, "output": 0, "peak_multiplier": 3},
        peak_hours=[[5, 6]],
    )
    client = FakeClient(make_response(cached=0, prompt=1_000_000, completion=0))
    result = run(db, client, model_id=model.id, now=datetime(2026, 11, 10, 5, 30, tzinfo=UTC))
    assert result.cost_usd == pytest.approx(3.0)
    assert result.usage["is_peak"] is True
    # 02:00 UTC is a peak for the seed model, but not for this one
    client = FakeClient(make_response(cached=0, prompt=1_000_000, completion=0))
    result = run(db, client, model_id=model.id, now=PEAK)
    assert result.cost_usd == pytest.approx(1.0)
    assert usage_rows(db)[-1].is_peak is False


def test_model_without_peak_hours_does_not_defer_backfill(db):
    model = new_model(db, new_provider(db), peak_hours=[])
    client = FakeClient(make_response())
    run(db, client, model_id=model.id, priority="backfill", now=PEAK)
    assert len(client.calls) == 1


def test_thinking_only_for_deepseek_kind(db):
    compat = new_model(db, new_provider(db))
    client = FakeClient(make_response(), make_response())
    run(db, client, model_id=compat.id, thinking=True)
    run(db, client)
    assert "extra_body" not in client.calls[0]
    assert client.calls[1]["extra_body"] == {"thinking": {"type": "disabled"}}


def test_model_without_json_mode_has_no_response_format_and_strips_fence(db):
    model = new_model(db, new_provider(db), json_mode=False)
    fenced = '```json\n{"a": 1}\n```'
    client = FakeClient(make_response(content=fenced))
    result = run(db, client, model_id=model.id)
    assert "response_format" not in client.calls[0]
    assert result.data == {"a": 1}
    assert result.text == fenced


def test_model_without_json_mode_garbage_is_bad_response(db):
    model = new_model(db, new_provider(db), json_mode=False)
    client = FakeClient(make_response(content="sorry, no json here"))
    with pytest.raises(LLMBadResponse, match="invalid JSON"):
        run(db, client, model_id=model.id)
    assert usage_rows(db)[0].ok is False


def test_fenced_json_is_parsed_with_json_mode_too(db):
    client = FakeClient(make_response(content='```\n{"a": 2}\n```'))
    assert run(db, client).data == {"a": 2}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('```json\n{"a": 1}\n```', '{"a": 1}'),
        ('  ```JSON\n{"a": 1}```  ', '{"a": 1}'),
        ('```\n{"a": 1}\n```', '{"a": 1}'),
        ('{"a": "```"}', '{"a": "```"}'),
        ("plain", "plain"),
    ],
)
def test_strip_fence(text, expected):
    assert _strip_fence(text) == expected


def test_cache_from_openai_cached_tokens(db):
    usage = SimpleNamespace(
        prompt_tokens=1000,
        completion_tokens=100,
        prompt_tokens_details=SimpleNamespace(cached_tokens=300),
    )
    assert parse_usage(usage)["cached_tokens"] == 300
    assert parse_usage(usage)["input_tokens"] == 700
    response = make_response()
    response.usage = usage
    result = run(db, FakeClient(response))
    assert result.usage["cached_tokens"] == 300
    assert usage_rows(db)[0].cached_tokens == 300


def test_deepseek_cache_field_wins_over_cached_tokens():
    usage = SimpleNamespace(
        prompt_tokens=1000,
        completion_tokens=1,
        prompt_tokens_details=SimpleNamespace(prompt_cache_hit_tokens=500, cached_tokens=300),
    )
    assert parse_usage(usage)["cached_tokens"] == 500


def test_model_max_output_tokens_caps_max_tokens(db):
    capped = new_model(db, new_provider(db), max_output_tokens=100)
    client = FakeClient(make_response(), make_response(), make_response())
    run(db, client, model_id=capped.id, purpose="extraction")
    run(db, client, model_id=capped.id, purpose="extraction", max_tokens=50)
    run(db, client, purpose="extraction")
    assert [c["max_tokens"] for c in client.calls] == [100, 50, 16000]


def test_usage_and_result_carry_model_name_and_id(db):
    model = new_model(db, new_provider(db), name="acme-large")
    client = FakeClient(make_response())
    result = run(db, client, model_id=model.id)
    assert (result.model, result.model_id) == ("acme-large", model.id)
    (row,) = usage_rows(db)
    assert (row.model, row.model_id) == ("acme-large", model.id)


def test_auth_error_text_names_provider_and_hides_api_text(db):
    model = new_model(db, new_provider(db, name="Acme"))
    client = FakeClient(status_error(401, "bad key sk-secret123"))
    with pytest.raises(LLMAuthError) as info:
        run(db, client, model_id=model.id)
    assert "«Acme»" in str(info.value)
    assert "sk-secret123" not in str(info.value)


def test_rejected_text_names_provider(db):
    model = new_model(db, new_provider(db, name="Acme"))
    client = FakeClient(status_error(400, "too long"))
    with pytest.raises(LLMRejected) as info:
        run(db, client, model_id=model.id)
    assert "Запрос отклонён провайдером «Acme» (HTTP 400): too long" in str(info.value)


# --- clients cache -----------------------------------------------------------------------


class FakeOpenAI:
    created: list[dict] = []

    def __init__(self, **kwargs):
        FakeOpenAI.created.append(kwargs)


@pytest.fixture
def fake_openai(monkeypatch):
    FakeOpenAI.created = []
    monkeypatch.setattr(client_module, "_clients", {})
    monkeypatch.setattr(client_module.openai, "OpenAI", FakeOpenAI)
    return FakeOpenAI


def test_client_is_created_with_provider_key_and_address_and_cached(db, fake_openai):
    provider = new_provider(db, name="Acme", url="https://api.acme.example/v1", key="sk-acme-1")
    model = new_model(db, provider)
    settings = env_settings(None)
    first = get_client(reg.resolve_model(db, "ping", model.id), settings, db)
    second = get_client(reg.resolve_model(db, "ping", model.id), settings, db)
    assert first is second
    assert len(fake_openai.created) == 1
    created = fake_openai.created[0]
    assert created["api_key"] == "sk-acme-1"
    assert created["base_url"] == "https://api.acme.example/v1"
    assert created["max_retries"] == 0


def test_provider_update_gives_a_new_client(db, fake_openai):
    provider = new_provider(db, name="Acme", key="sk-acme-1")
    model = new_model(db, provider)
    settings = env_settings(None)
    first = get_client(reg.resolve_model(db, "ping", model.id), settings, db)
    reg.set_provider_key(db, provider.id, "sk-acme-2")
    second = get_client(reg.resolve_model(db, "ping", model.id), settings, db)
    assert second is not first
    assert [c["api_key"] for c in fake_openai.created] == ["sk-acme-1", "sk-acme-2"]
    # the stale client of the provider is dropped from the cache
    assert [k[0] for k in client_module._clients] == [provider.id]


def test_get_client_uses_env_key_only_for_deepseek(db, fake_openai):
    resolved = reg.resolve_model(db, "ping")
    get_client(resolved, env_settings("sk-env-key"), db)
    assert fake_openai.created[0]["api_key"] == "sk-env-key"
    assert fake_openai.created[0]["base_url"] == "https://api.deepseek.com"


def test_get_client_without_key_caches_nothing(db, fake_openai):
    resolved = reg.resolve_model(db, "ping")
    with pytest.raises(LLMError, match="нет ключа"):
        get_client(resolved, env_settings(None), db)
    assert fake_openai.created == []
    assert client_module._clients == {}


def test_forecast_link_has_its_own_max_tokens_entry():
    assert client_module.MAX_TOKENS["forecast_link"] == 8000


def test_outcome_hint_has_its_own_max_tokens_entry():
    assert client_module.MAX_TOKENS["outcome_hint"] == 2000


def test_channel_view_has_its_own_max_tokens_entry():
    assert client_module.MAX_TOKENS["channel_view"] == 4000
