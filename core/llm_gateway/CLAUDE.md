# core/llm_gateway — the only LLM call point: model choice, budget, retries, cost, usage records

Model choice, `call_llm`, `max_tokens`, budget, `purpose`, reactions by caller, registry, estimates: `docs/architecture/llm-gateway.md`.

## Entry points
- `client.py` (`call_llm`, `get_client`, `MAX_TOKENS`), `errors.py` (`LLMError` subclasses), `pricing.py` (pure: `check_budget`, `call_cost`, `is_peak`).
- `split.py` (`split_on_reject`), `stats.py` (`llm_usage` readers, `estimate_cost`), `registry.py` (providers, models, `llm_routes`), `purposes.py` (`base_purpose`).
- `ping.py` — manual paid check; never run automatically; tests only with a fake `client`.

## Invariants
- `openai` only in `client.py`. Thinking only for `kind == "deepseek"`: `extra_body` always sent, `enabled` only with `thinking=True`; other kinds get none.
- `call_llm` order: `resolve_model` → peak → `check_budget` → client → call. Disabled/missing model or provider, no key, budget, peak → no call, no `llm_usage` row; no fallback model.
- `max_tokens` always sent: argument, else `MAX_TOKENS[base_purpose(purpose)]`, else `DEFAULT_MAX_TOKENS` (8000), capped by model `max_output_tokens`. New `purpose` → add to `MAX_TOKENS`.
- `finish_reason == "length"` or a bad answer: row `ok=false` with real cost, then `LLMBadResponse`; the gateway never retries it, callers do.
- Retries only `RETRYABLE` (`RETRY_PAUSES`, blocking sleep); one row per call.
- Budget check is not atomic: overspend ≤ concurrent callers × one call (capped by `max_tokens`). No lock, do not "fix"; hard limit is in the provider account.
- `registry.py`: changing functions only `flush`; key only encrypted (`api_key_enc`), never in `LLMSetupError` text or URL; `base_url` change wipes the key; `kind` immutable.
- `registry.py`: a routed model (incl. `default`) can't be disabled/deleted; `updated_at` from the Python clock (client cache key).

## Traps
- JSON mode needs the word "JSON" in the prompt; not checked.
- `LLMAuthError`: API text never logged or stored (may hold the key). Keep it so.
- `DEEPSEEK_API_KEY` fallback only for `kind == "deepseek"` with no key in the database.
- `registry` must not import `stats` (`stats` imports `registry`).
- `estimate_cost` uses only the chosen model's history, else `FALLBACK_COST_*`: a test adding `LlmUsage` sets `model_id` (`seed_model_id(db)`).

## Tests
`tests/test_llm_*.py`; no real LLM: `client=FakeClient(make_response(...))`, `now=`, `sleep=lambda s: None` (`tests/test_llm_client.py`).
No `client=` → patch `client_module._clients`, `client_module.get_settings`, or `fake_openai`. Rows: `new_provider`, `new_model`, `route`, `env_settings` (`tests/test_llm_registry.py`); seed model `deepseek-flash` is in every test database.

## See also
`core/db/settings.py` (`monthly_limit_usd`, `reserve_usd`), `core/secrets_box.py`, `core/worker_status.py` (`redact`, `provider_secrets`), `tests/CLAUDE.md` (`FakeLLM`).
