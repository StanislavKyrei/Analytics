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
from core.llm_gateway.client import parse_usage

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
        ("ping", 50),
        ("something_new", 8000),
    ],
)
def test_max_tokens_by_purpose(db, purpose, expected):
    client = FakeClient(make_response())
    run(db, client, purpose=purpose)
    assert client.calls[0]["max_tokens"] == expected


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


def test_uses_settings_from_database(db):
    set_setting(
        db, "llm_prices", {"input": 1, "input_cached": 0, "output": 0, "peak_multiplier": 1}
    )
    set_setting(db, "monthly_limit_usd", 1)
    client = FakeClient(make_response(cached=0, prompt=1_000_000, completion=0))
    result = run(db, client)
    assert result.cost_usd == pytest.approx(1.0)
    with pytest.raises(BudgetExceeded):
        run(db, client)


def test_no_api_key_and_no_client(db, monkeypatch):
    monkeypatch.setattr(client_module, "_client", None)
    monkeypatch.setattr(
        client_module, "get_settings", lambda: SimpleNamespace(deepseek_api_key=None)
    )
    with pytest.raises(LLMError, match="DEEPSEEK_API_KEY не задан"):
        call_llm(db, purpose="ping", priority="daily", system="s", user="u", now=OFF_PEAK)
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
    assert f"Запрос отклонён DeepSeek (HTTP {code}): context too long" in str(info.value)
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
    assert str(info.value) == f"Ключ DeepSeek не принят (HTTP {code})"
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
