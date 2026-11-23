"""The single entry point for LLM calls: model choice, budget check, retries, cost, usage record."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import openai
from sqlalchemy.orm import Session

from core.config import Settings, get_settings
from core.db.models import LlmProvider, LlmUsage
from core.db.settings import get_setting
from core.llm_gateway.errors import LLMAuthError, LLMBadResponse, LLMError, LLMRejected
from core.llm_gateway.pricing import call_cost, check_budget, is_peak
from core.llm_gateway.purposes import base_purpose
from core.llm_gateway.registry import ResolvedModel, provider_api_key, resolve_model
from core.llm_gateway.stats import month_spent

log = logging.getLogger(__name__)

# Pauses (seconds) before the 1st and the 2nd retry.
RETRY_PAUSES = (2, 5)
RETRYABLE = (
    openai.APIConnectionError,  # includes APITimeoutError
    openai.RateLimitError,
    openai.InternalServerError,
)

# Output limit per base purpose (`*_trial` share the limit of the real purpose); it caps
# the cost of a runaway answer. A larger answer is cut and treated as a bad response.
MAX_TOKENS: dict[str, int] = {
    "extraction": 16000,
    "metric_run": 4000,
    "digest": 16000,
    "draft": 4000,
    "channel_quick": 2000,
    "profile": 4000,
    "theses": 8000,
    "forecast_link": 8000,
    "outcome_hint": 2000,
    "channel_view": 4000,
    "ping": 50,
}
DEFAULT_MAX_TOKENS = 8000


@dataclass
class LLMResult:
    text: str
    data: dict[str, Any] | None
    cost_usd: float
    usage: dict[str, Any] = field(default_factory=dict)
    model: str = ""
    model_id: int | None = None


# Clients by (provider id, provider `updated_at`): a changed key or address gives a new client.
_clients: dict[tuple[int, datetime], openai.OpenAI] = {}


def get_client(model: ResolvedModel, settings: Settings, session: Session) -> openai.OpenAI:
    """Lazily created client of the model's provider (OpenAI-compatible SDK); no SDK retries.

    The key is read (decrypted) only when the client is created. No key: LLMError, nothing cached.
    """
    cache_key = (model.provider_id, model.provider_updated_at)
    client = _clients.get(cache_key)
    if client is not None:
        return client
    provider = session.get(LlmProvider, model.provider_id)
    key = provider_api_key(provider, settings) if provider is not None else None
    if not key:
        raise LLMError(
            f"У провайдера «{model.provider_name}» нет ключа: введите его в «Модели LLM»."
        )
    client = openai.OpenAI(api_key=key, base_url=model.base_url, max_retries=0, timeout=120)
    for old in [k for k in _clients if k[0] == model.provider_id]:
        del _clients[old]
    _clients[cache_key] = client
    return client


_FENCE = re.compile(r"^\s*```[A-Za-z]*[ \t]*\n?(.*?)\n?[ \t]*```\s*$", re.DOTALL)


def _strip_fence(text: str) -> str:
    """Text without a surrounding markdown code fence (```json ... ```), else unchanged."""
    match = _FENCE.match(text)
    return match.group(1) if match else text


def _int(value: Any) -> int:
    return int(value) if isinstance(value, int | float) else 0


def parse_usage(usage: Any) -> dict[str, int]:
    """Token counts from the response `usage`.

    `input_tokens` is the input WITHOUT cache hits. The cache hits are read from
    `prompt_tokens_details.prompt_cache_hit_tokens` (DeepSeek), then the top-level
    `prompt_cache_hit_tokens`, then `prompt_tokens_details.cached_tokens` (OpenAI).
    Reasoning tokens are informational only.
    """
    if usage is None:
        return {"input_tokens": 0, "cached_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0}
    prompt = _int(getattr(usage, "prompt_tokens", 0))
    details = getattr(usage, "prompt_tokens_details", None)
    cached = _int(getattr(details, "prompt_cache_hit_tokens", None))
    if not cached:
        cached = _int(getattr(usage, "prompt_cache_hit_tokens", None))
    if not cached:
        cached = _int(getattr(details, "cached_tokens", None))
    cached = min(cached, prompt)
    completion_details = getattr(usage, "completion_tokens_details", None)
    return {
        "input_tokens": prompt - cached,
        "cached_tokens": cached,
        "output_tokens": _int(getattr(usage, "completion_tokens", 0)),
        "reasoning_tokens": _int(getattr(completion_details, "reasoning_tokens", None)),
    }


def _record(
    session: Session,
    *,
    now: datetime,
    purpose: str,
    priority: str,
    model: ResolvedModel,
    tokens: dict[str, int],
    cost: float,
    peak: bool,
    ok: bool,
    error: str | None,
    items: int | None,
) -> None:
    session.add(
        LlmUsage(
            ts=now,
            purpose=purpose,
            priority=priority,
            model=model.model_name,
            model_id=model.model_id,
            input_tokens=tokens["input_tokens"],
            cached_tokens=tokens["cached_tokens"],
            output_tokens=tokens["output_tokens"],
            cost_usd=cost,
            is_peak=peak,
            ok=ok,
            error=error[:1000] if error else None,
            items=items,
        )
    )
    session.commit()


def call_llm(
    session: Session,
    *,
    purpose: str,
    priority: str,
    system: str,
    user: str,
    json_mode: bool = True,
    thinking: bool = False,
    items: int | None = None,
    max_tokens: int | None = None,
    client: Any = None,
    now: datetime | None = None,
    sleep: Callable[[float], None] = time.sleep,
    model_id: int | None = None,
) -> LLMResult:
    """Call the LLM of the purpose's model. Commits the session after writing `llm_usage`.

    The model is `model_id` if given, else the route of `purpose`, else `default` (registry).
    Raises BudgetExceeded / PeakHoursDeferred (nothing is called or recorded),
    LLMBadResponse (answer is unusable; usage is recorded), LLMError (model or provider missing
    or disabled, no provider key: nothing is recorded; retries exhausted or other API error:
    a failed row is recorded), and its subclasses LLMRejected (HTTP 4xx except 401/403/429)
    and LLMAuthError (401/403); neither is retried.
    The thinking mode of DeepSeek is ON by default, so for `deepseek` providers it is always set
    explicitly; other providers get no `thinking`. `response_format` is sent only if `json_mode`
    and the model supports it; the answer is parsed after stripping a ```json fence.
    `max_tokens` defaults to MAX_TOKENS[base_purpose(purpose)] (else DEFAULT_MAX_TOKENS), capped
    by the model's `max_output_tokens`; an answer cut by it (`finish_reason == "length"`) is
    recorded and raised as LLMBadResponse. With `client` the provider key is not read.
    """
    now = now or datetime.now(UTC)
    model = resolve_model(session, purpose, model_id)
    peak = is_peak(now, model.peak_hours)
    check_budget(
        month_spent(session, now),
        float(get_setting(session, "monthly_limit_usd", 20)),
        float(get_setting(session, "reserve_usd", 8)),
        priority,
        peak,
    )
    if client is None:
        client = get_client(model, get_settings(), session)

    limit = max_tokens or MAX_TOKENS.get(base_purpose(purpose), DEFAULT_MAX_TOKENS)
    if model.max_output_tokens:
        limit = min(limit, model.max_output_tokens)
    kwargs: dict[str, Any] = {
        "model": model.model_name,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "max_tokens": limit,
    }
    if model.provider_kind == "deepseek":
        kwargs["extra_body"] = {"thinking": {"type": "enabled" if thinking else "disabled"}}
    if json_mode and model.json_mode:
        kwargs["response_format"] = {"type": "json_object"}

    empty = {"input_tokens": 0, "cached_tokens": 0, "output_tokens": 0}
    record = {
        "now": now,
        "purpose": purpose,
        "priority": priority,
        "model": model,
        "peak": peak,
        "items": items,
    }

    def _record_failure(exc: Exception) -> None:
        _record(
            session,
            tokens=empty,
            cost=0.0,
            ok=False,
            error=f"{type(exc).__name__}: {exc}",
            **record,
        )

    response = None
    pauses = list(RETRY_PAUSES)
    while True:
        try:
            response = client.chat.completions.create(**kwargs)
            break
        except RETRYABLE as exc:
            if not pauses:
                log.error("LLM call failed after retries (%s): %s", purpose, exc)
                _record_failure(exc)
                raise LLMError(f"LLM недоступен после повторов: {exc}") from exc
            pause = pauses.pop(0)
            log.warning("LLM call failed (%s), retry in %s s: %s", purpose, pause, exc)
            sleep(pause)
        except openai.APIStatusError as exc:
            code = exc.status_code
            if code in (401, 403):
                # The API text may contain a part of the key: keep it out of logs and records.
                log.error("LLM key rejected (%s, %s): HTTP %s", purpose, model.provider_name, code)
                _record(
                    session,
                    tokens=empty,
                    cost=0.0,
                    ok=False,
                    error=f"LLMAuthError: HTTP {code}",
                    **record,
                )
                raise LLMAuthError(
                    f"Ключ провайдера «{model.provider_name}» не принят (HTTP {code})"
                ) from exc
            if 400 <= code < 500:
                text = str(exc.message or exc.body or "")[:500]
                log.error("LLM request rejected (%s): HTTP %s: %s", purpose, code, text)
                _record_failure(exc)
                raise LLMRejected(
                    f"Запрос отклонён провайдером «{model.provider_name}» (HTTP {code}): {text}"
                ) from exc
            log.error("LLM call failed (%s): %s", purpose, exc)
            _record_failure(exc)
            raise LLMError(f"Ошибка LLM: {exc}") from exc
        except openai.OpenAIError as exc:
            log.error("LLM call failed (%s): %s", purpose, exc)
            _record_failure(exc)
            raise LLMError(f"Ошибка LLM: {exc}") from exc

    tokens = parse_usage(getattr(response, "usage", None))
    cost = call_cost(
        tokens["input_tokens"],
        tokens["cached_tokens"],
        tokens["output_tokens"],
        model.prices,
        peak,
    )
    if tokens["reasoning_tokens"]:
        log.warning("LLM spent %s reasoning tokens (%s)", tokens["reasoning_tokens"], purpose)
    usage = {**tokens, "is_peak": peak}

    choices = getattr(response, "choices", None) or []
    text = (choices[0].message.content or "") if choices else ""

    data: dict[str, Any] | None = None
    error: str | None = None
    truncated = bool(choices) and getattr(choices[0], "finish_reason", None) == "length"
    if truncated:
        error = "truncated by max_tokens"
    elif not text.strip():
        error = "empty response"
    elif json_mode:
        try:
            parsed = json.loads(_strip_fence(text))
        except ValueError as exc:
            error = f"invalid JSON: {exc}"
        else:
            if isinstance(parsed, dict):
                data = parsed
            else:
                error = "JSON is not an object"

    # The call is paid in any case, so usage is recorded before a bad answer is raised.
    _record(session, tokens=tokens, cost=cost, ok=error is None, error=error, **record)
    if truncated:
        raise LLMBadResponse("Некорректный ответ модели: ответ обрезан по max_tokens")
    if error:
        raise LLMBadResponse(f"Некорректный ответ модели: {error}")
    return LLMResult(
        text=text,
        data=data,
        cost_usd=cost,
        usage=usage,
        model=model.model_name,
        model_id=model.model_id,
    )
