# LLM gateway

The only place that calls an LLM is `call_llm` in `core/llm_gateway/client.py` (`openai` is imported only there).
Rules for editing the gateway code, retries and the fake `client` in tests — `core/llm_gateway/CLAUDE.md`.

## Model choice
- `resolve_model` (`core/llm_gateway/registry.py`) takes the explicit `model_id`, else the route model of the `purpose` from `settings.llm_routes`
  (`route_key` via `base_purpose`; an unknown purpose, `ping` and a `null` route — `default`).
- No model, or the model or its provider is disabled — `LLMError` with no `llm_usage` row; the gateway never switches to another model by itself.
- Prices, peak hours, `json_mode`, `max_output_tokens` belong to the model (`llm_models`); base URL and key — to its provider (`llm_providers`).
  The budget (limit and reserve) is shared by all models.
- `thinking` is sent only to providers with `kind=deepseek`. DeepSeek has thinking on by default, so for them `extra_body={"thinking": ...}` is always sent:
  `disabled`, and `enabled` only with `thinking=True`. `openai_compat` providers get no `extra_body`.
- `openai` clients are cached in `_clients` by (`provider_id`, provider `updated_at`): a change of key or URL gives a new client, the old one is dropped.
  The key is read and decrypted once, when the client is created (`registry.provider_api_key`, `max_retries=0`).
- Fallback key `DEEPSEEK_API_KEY` — only for `kind == "deepseek"` and only when the provider has no key in the database; an unreadable ciphertext gives `None`, no fallback.
  No key — `LLMError` `У провайдера «X» нет ключа…` with no `llm_usage` row.
- The settings keys `peak_hours_utc` and `llm_prices` stay in `settings` but the gateway does not read them.
  Seed values (the default provider, model and prices) live only in migration `0016_llm_models.py`.

## Trial runs and model comparison
- Admin trial runs (extraction, metric, digest, profile, draft) accept an optional `model_id`: the route checks it (`resolve_model`, error — 400)
  and calls the core with `functools.partial(llm, model_id=...)`; without it the task's model is used.
  The result shows the model and the cost of the run (`web/routes/llm.py`: `model_choices`, `trial_llm`).
- Gold run (`POST /prompts/{id}/gold-run`, `web/routes/prompts.py`) is a trial too: `purpose=extraction_trial`, synchronous, `model_id` as above.
  `run_gold` writes `gold_runs` (model, cost, scores); the route commits and redirects to `/gold`.
  Budget, peak hours, `LLMError` and an empty gold set — rollback and 400, no row.
- `python -m core.llm_gateway.ping [--model ID]` — a manual key check, one paid call. Without `--model` — the `default` model (`purpose="ping"`).
  An unknown or disabled id — a message to stderr and exit code 1, no call. Prints `Модель: label (model_name), провайдер X`.
  Never run it automatically or from tests.

## `call_llm`
`call_llm(session, *, purpose, priority, system, user, json_mode=True, thinking=False, items=None, max_tokens=None, model_id=None, ...)` → `LLMResult`
(`text`, `data`, `cost_usd`, `usage`, `model` — model name at the provider, `model_id`).
- `priority` — `daily` or `backfill` (`PRIORITIES`); `items` — posts in the batch (for the average cost); `thinking` is off by default.
  `llm_usage.model` / `llm_usage.model_id` — name and id of the chosen model.
- Order: `resolve_model` → peak by the model's hours → `check_budget` → client → call.
  With `client=` passed, the provider key is not read or checked (model and provider being enabled still is).
- JSON mode: `response_format` is sent only if the caller asks for JSON (`json_mode=True`) and the model has `json_mode`.
  The answer is parsed after stripping a ```` ```json … ``` ```` fence (`_strip_fence`); invalid — `LLMBadResponse`. `LLMResult.text` is the raw text.
- JSON mode needs the word "JSON" in the prompt text; the gateway does not check it. A new prompt without it may be rejected by the API.
  Both `USER_INSTRUCTION`s (`core/extraction/build.py`, `core/metrics/only.py`) contain it; `tests/test_extraction_build.py` checks it.
- Input cache (`parse_usage`): `prompt_tokens_details.prompt_cache_hit_tokens` (DeepSeek), else `usage.prompt_cache_hit_tokens`,
  else `prompt_tokens_details.cached_tokens` (OpenAI). `llm_usage.input_tokens` is input without cache hits; the cache is priced at `input_cached`.
  Reasoning tokens are only in `usage` and a log warning; they are not priced separately.
- Retries only for `RETRYABLE` (network and timeout, 429, 5xx) with pauses `RETRY_PAUSES` (2 and 5 s, 3 attempts in total).
  Other 4xx — `LLMRejected`, 401/403 — `LLMAuthError`, no retries. Retries write no rows: only the final result goes to `llm_usage`.
  The pause is blocking (`sleep`): the worker waits.
- Exception texts name the provider: `Ключ провайдера «X» не принят (HTTP 401)`, `Запрос отклонён провайдером «X» (HTTP …): …`.

## Output limit (`max_tokens`)
The gateway always sends `max_tokens` (it caps the cost of a runaway answer): the explicit parameter, else `MAX_TOKENS[base_purpose(purpose)]`
(`core/llm_gateway/client.py`), else `DEFAULT_MAX_TOKENS`; if the model has `max_output_tokens`, the smaller value. `*_trial` uses the limit of the working purpose.

| base purpose | `max_tokens` |
|---|---|
| `extraction`, `digest` | 16000 |
| `metric_run`, `draft`, `profile` | 4000 |
| `channel_quick` | 2000 |
| `ping` | 50 |
| `theses`, `forecast_link` | 8000 (entries in `MAX_TOKENS`) |
| `outcome_hint` | 2000 (entry in `MAX_TOKENS`) |
| `channel_view` | 4000 (entry in `MAX_TOKENS`) |
| others | 8000 (`DEFAULT_MAX_TOKENS`) |

A new `purpose` without an entry in `MAX_TOKENS` gets 8000: a large answer will hit the limit.
An answer cut by the limit (`finish_reason == "length"`) is `LLMBadResponse` `ответ обрезан по max_tokens`, even if the cut text looks like valid JSON;
the `llm_usage` row is written (`ok=false`, `error="truncated by max_tokens"`, real cost). Callers handle it as any bad answer.

## Budget
Settings keys (read via `get_setting`), shared by all models:
- `monthly_limit_usd` (20) and `reserve_usd` (8); the month's spending (UTC) is `month_spent` over `llm_usage`.
- Peak hours belong to the model (`llm_models.peak_hours_utc`, `[]` — no peak): UTC hours, start inclusive, end exclusive; start > end wraps past midnight.
- Prices belong to the model (`llm_models.prices`): USD per 1M tokens — `input`, `input_cached`, `output`, `peak_multiplier` (peak price × multiplier). No fallback prices in code.
- Admin input limits: `monthly_limit_usd` > 0 and ≤ `MAX_MONTHLY_LIMIT_USD` (100; to go higher, raise the constant), `reserve_usd` from 0 to the limit (`web/routes/settings.py`).
  Prices and peak hours are entered only in the model form on `/llm`: `input` and `output` > 0, `input_cached` ≥ 0, `peak_multiplier` ≥ 1;
  parsing — `parse_prices` and `parse_peak_hours` from `web/routes/settings.py` (`/settings` has no price or peak forms).
- `check_budget` (`core/llm_gateway/pricing.py`): `daily` — `BudgetExceeded` if spent ≥ `monthly_limit_usd`, peak does not matter;
  `backfill` — `BudgetExceeded` if spent ≥ `monthly_limit_usd - reserve_usd` (the reserve is for `daily` only), else `PeakHoursDeferred` in peak.
  The budget is checked before the peak; on `BudgetExceeded` / `PeakHoursDeferred` nothing is called or written.

## Acceptable overspend
- The budget check is not atomic: `check_budget` reads spending before the call, the `llm_usage` row is written after the answer.
  Callers checking at the same time see the same remainder and all call the LLM.
  A lock over the whole LLM call would block web and worker for the answer time, so there is none — a deliberate trade-off, do not "fix" it.
- Upper bound: concurrent callers (worker + open admin requests) × the cost of one call; one call is capped by `max_tokens` (table above) plus input, × `peak_multiplier` in peak.
- Failed calls (network, timeout, 429, 5xx, `LLMRejected`) are written with `cost 0` though the provider may have charged them: `month_spent` understates them.
- Safety net for both — a hard spending limit in the provider's account (DeepSeek: platform.deepseek.com); the admin monthly limit stays soft.

## Recording and commit
- The gateway writes the `llm_usage` row itself and calls `session.commit()` — committing whatever the caller has already added to the session.
- So a caller calls the LLM before its own changes and saves the result after; on refusal — `session.rollback()` (as `web/routes/*` do).
- A paid answer is always recorded, even a bad one (empty, not JSON, not an object): `ok=false`, real tokens and cost, then `LLMBadResponse` is raised;
  `cost_usd` is not returned to the caller. The gateway does not retry it — callers do.
- `LLMAuthError`: the API response text is written neither to the log nor to `llm_usage` (it may contain part of the key). Do not "improve" this.

## Purposes
`purpose` goes to `llm_usage.purpose`, `priority` — to `llm_usage.priority`.

| purpose | Caller | priority |
|---|---|---|
| `extraction` | `extraction_step`; `post_reextract` | `daily` (stream, `post_reextract`) / `backfill` (history) |
| `metric_run` | `metric_runs_step` | `backfill` |
| `channel_quick`, `profile`, `digest`, `draft` | worker steps; `profile_rebuild`, `digests_build`, `draft_create` | `daily` |
| `theses` | worker step `theses` (after `digest`) | `daily` |
| `forecast_link` | worker step `forecast_link` (after `extraction`) | `daily` for stream forecasts, `backfill` for history |
| `outcome_hint` | worker step `outcome_hint` (after `theses`) | `daily` |
| `channel_view` | weekly channel view (`core/profile/view.py`): worker step; button on the channel page | `backfill` (step) / `daily` (button) |
| `extraction_trial`, `metric_trial`, `digest_trial`, `profile_trial`, `draft_trial` | admin trial runs | `daily` |
| `ping` | `python -m core.llm_gateway.ping` | `daily` |

`theses`, `forecast_link`, `outcome_hint` have no trial run and no `estimate_cost` call, so they have no `BASE_PURPOSE` entry and fall under `FALLBACK_COST_EXTRACTION` in `fallback_cost`.
`channel_view` has no trial run either; its button is estimated by `estimate_cost(session, "channel_view", 1)`, and without history `fallback_cost` gives the digest price `FALLBACK_COST_DIGEST`.
`base_purpose` (`core/llm_gateway/purposes.py`, no imports; re-exported in `stats.py`) maps `*_trial` to the working purpose (`metric_trial` → `metric_run`):
a trial is routed and priced by the history of the real purpose. `registry` does not import `stats` (`stats` imports `registry`).

## Exceptions
All are subclasses of `LLMError` (`core/llm_gateway/errors.py`). Worker steps are wrapped by `run_llm_steps` (`docs/architecture/worker-tick.md`).

| Exception | When | `llm_usage` row |
|---|---|---|
| `BudgetExceeded` | `check_budget`: limit (`daily`) or limit minus reserve (`backfill`) | none |
| `PeakHoursDeferred` | `backfill` in the model's peak hours | none |
| `LLMRejected` | HTTP 4xx except 401/403/429; no retries | `ok=false`, tokens 0, `error` = API text |
| `LLMAuthError` | HTTP 401/403; no retries | `ok=false`, `error` = `LLMAuthError: HTTP <code>` (no API text); the exception text names the provider |
| `LLMBadResponse` | empty, not JSON, not an object, cut by `max_tokens`; in `run_metric_only` also "no `values`" | `ok=false`, **real** tokens and cost, `error` = reason; for "no `values`" the gateway writes `ok=true` |
| `LLMError` | no provider key; model or provider disabled or missing; retries exhausted (network, 429, 5xx); other API error | no key / no model — none; otherwise `ok=false`, tokens 0 |

### Reactions by caller
| Exception | Caller | Reaction |
|---|---|---|
| `BudgetExceeded` | `extraction_step` (`core/extraction/step.py`), `metric_runs_step` (`core/metrics/runs.py`) | the step ends; posts stay `new`, the run stays `running` |
| `BudgetExceeded` | `theses_step`, `forecast_link_step`, `outcome_hint_step` | re-raise; `run_llm_steps` catches; rows unchanged |
| `BudgetExceeded` | `web/routes/*` | rollback, 400 `Месячный лимит расходов на LLM исчерпан.` |
| `BudgetExceeded` | extraction trial run (`web/routes/prompts.py`) | rows done so far + a warning |
| `PeakHoursDeferred` | `extraction_step` | skips history only (the stream is already processed) |
| `PeakHoursDeferred` | `metric_runs_step` | the step ends |
| `PeakHoursDeferred` | `forecast_link_step` | re-raises (stream calls made earlier in the tick are already committed) |
| `PeakHoursDeferred` | web | calls only `daily`; catches it for completeness |
| `LLMRejected` | `extraction_step` | `split_on_reject` halves down to one post; that post becomes `error` |
| `LLMRejected` | `metric_runs_step` | `split_on_reject`; a single rejected post is skipped, the cursor moves on |
| `LLMRejected` | `quick_analysis_step`, `profile_step` | the error is saved in the channel; retry only by the button |
| `LLMRejected` | `digest_step` | an attempt in `digest_attempts` |
| `LLMRejected` | `theses_step` | an attempt in `digests.theses_attempts`; the call is not repeated |
| `LLMRejected` | `forecast_link_step` | `link_attempts` + 1 for every forecast of the batch; the call is not repeated |
| `LLMRejected` | `outcome_hint_step` | `questions.hint = {"error": ...}`, `hint_at = now`; the call is not repeated |
| `LLMRejected` | `post_reextract` | post `error`, 400 |
| `LLMRejected` | other `web/routes/*` | 400 `Ошибка обращения к LLM: …` |
| `LLMAuthError` | worker steps | re-raise; `run_llm_steps` sets `auth_failed`, the remaining steps of the tick are skipped |
| `LLMAuthError` | web | 400 `Ошибка обращения к LLM: …` |
| `LLMBadResponse` | `extract_posts`, `build_digest`, `create_draft`, `build_profile`, `analyze_quick` | retry up to `MAX_ATTEMPTS` = 2, then `ExtractionFailed` (posts `error`), `DigestFailed` (slot attempt), `DraftFailed`, error in the channel |
| `LLMBadResponse` | `theses_step` | `ThesesSchemaError` after two calls: `theses_attempts` + 1; on the second run the digest is closed |
| `LLMBadResponse` | `forecast_link_step` | `LinkSchemaError` after two calls: `forecasts.link_attempts` + 1 for every forecast of the batch; a forecast with two attempts is not taken again |
| `LLMBadResponse` | `outcome_hint_step` | `HintSchemaError` after two calls: `hint = {"error": ...}`, `hint_at = now`; the question is not taken for 7 days |
| `LLMBadResponse` | `metric_runs_step` | one immediate retry of the same batch; a second bad answer skips the batch (cursor forward, `done` grows, no values, `log.warning`) |
| `LLMError` | `extraction_step`, `metric_runs_step` | the step ends, `log.error` |
| `LLMError` | profile, quick analysis, digest, theses, forecast link, outcome hint steps | re-raise; `run_llm_steps` writes `last_error`; `theses`, `forecast_link`, `outcome_hint` write nothing (no counter, `hint_at` empty) |
| `LLMError` | web | 400 `Ошибка обращения к LLM: …` |

`split_on_reject(items, call, on_result, on_reject)` (`core/llm_gateway/split.py`): on `LLMRejected` it halves the batch and retries each half;
a successful part goes to `on_result` at once (the caller saves and commits), a rejected single post — to `on_reject`.
Other exceptions propagate; parts already handled are not lost. Used by `extraction_step`, `metric_runs_step`, the extraction trial run.

## Registry (`core/llm_gateway/registry.py`)
Providers and models in the database, no `openai` and no network.
- Changing functions only `flush`; the caller (a web route) commits. Input and prohibition errors — `LLMSetupError` (Russian text); model choice errors at call time — `LLMError`.
- The provider key is stored only as ciphertext (`api_key_enc`, `core/secrets_box.py`); it never appears in an `LLMSetupError` text or in the URL.
  `validate_base_url`: https without credentials; plain http only for `LOCAL_HTTP_HOSTS` and loopback.
- A `base_url` change in `update_provider` wipes the key, so it cannot go to the new host. `kind` never changes after creation.
- A model in `llm_routes` (including `default`) cannot be disabled or deleted, nor its provider disabled;
  a provider with models and a model with `llm_usage` history cannot be deleted.
- `updated_at` is set explicitly from the Python clock (not `now()`, which is constant inside a transaction); provider clients are cached by it.
- `provider_secrets` returns all readable provider keys for `redact` (`core/worker_status.py`): a new secret field must get there.

## Cost estimate and statistics (`core/llm_gateway/stats.py`)
- `estimate_cost(session, purpose, n_posts, model_id=None)` = `n_posts` × `avg_cost_per_item(session, purpose, model_id)`
  (sum of costs ÷ sum of `items` over successful calls of `base_purpose`). Without `model_id` — the task's model (`registry.routed_model_id`);
  the history counts only rows of that model (`llm_usage.model_id`).
- A model without history gets fallback per-post costs, even if another model has history: `FALLBACK_COST_EXTRACTION` 0.0005 (all but the two below),
  `FALLBACK_COST_METRIC_ONLY` 0.0001 (`metric_run`), `FALLBACK_COST_DIGEST` 0.0005 (`digest`, per input post; `channel_view`, per view).
- `cache_share(session, purpose, model_id=None)` filters the same way.
- `model_stats(session, now, days=30)` — per model with calls in the window: `calls`, `ok_share`, `cost`, `avg_post_cost` (`extraction` only, ok, `items > 0`),
  `avg_input` (`input_tokens + cached_tokens`) and `avg_output` over successful calls; models without calls are absent.
- Other readers of `llm_usage`: `month_spent`, `spent_by_purpose`, `spent_by_day`, `version_stats`.

## Admin page `/llm` (`web/routes/llm.py`)
- Partials `_llm_providers.html`, `_llm_models.html`, `_llm_routes.html`; HTMX targets `#llm-providers`, `#llm-models`, `#llm-routes`.
- HTMX answer — the partial (200 with a message; 400 — `p.status.fail`); a plain form — 303 to `/llm` or the full page with 400. `LLMSetupError`/`IntegrityError` → `session.rollback()` and 400.
- Price and peak-hour forms live only in the model card here; the parsers come from `web/routes/settings.py`. How keys are shown — `docs/architecture/admin-security.md`.
