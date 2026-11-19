# Typical changes: what not to forget

Checklists for changes that cross several modules. Each point is a place that is easy to miss; details are in the named folder's `CLAUDE.md` or topic. `/task` spreads these places over subtasks, the implementer checks them before the report. A change that fits no recipe needs none.

## 1. Table or column
- Migration `core/db/migrations/versions/NNNN_<what>.py` with `downgrade` (`core/db/migrations/CLAUDE.md`); the model in `core/db/models.py` in the same change (`core/db/CLAUDE.md`).
- Tests in `tests/test_models.py`: defaults, each `CHECK` and unique index, migration downgrade.
- `core/db/migrations/CLAUDE.md`: name of the latest migration. `docs/architecture/migrations.md`: a table row (the table keeps the 3 latest: drop the oldest), and the index if idempotency rests on it. `tests/test_docs.py` checks both.
- MCP reads the table → add it to `READER_TABLES` (`mcp_server/db_role.py`). Never add tables with secrets.
- The column holds a secret → recipe 8.

## 2. New status
- The `*_STATUSES` constant in `core/db/models.py` and a migration recreating the `ck_*` check (sample: `0015_draft_publishing.py`). `downgrade` moves rows with the new status to an allowed old one.
- `STATUS_TONES` in `web/templating.py` (else `test_every_status_has_a_tone` fails); for a channel status also `STATUS_LABELS`.
- `docs/architecture/statuses.md`: the transition table or the entity's status description.
- Every `WHERE status = …` and `status IN (…)` in `core/` and `web/routes/`: the new status must land in the right selections and stay out of the wrong ones. Sidebar counters: `nav_counts`.

## 3. `settings` key
- Read only via `get_setting(session, key, default)`; the default lives in the reader's code. Write via `set_setting`; the caller commits.
- The value is needed at once → a migration with `ON CONFLICT (key) DO NOTHING` (sample: `0004_llm_usage.py`).
- A row in the `docs/architecture/settings.md` tables: meaning, default, who reads and writes.
- No secrets in `settings`.

## 4. New LLM task (`purpose`) and worker step
- `MAX_TOKENS` in `core/llm_gateway/client.py`: without an entry the answer limit is 8000.
- Own model for the task → a key in `ROUTE_KEYS` and a label in `ROUTE_LABELS` (`core/llm_gateway/registry.py`); without them the task uses the `default` model.
- Trial run → a `<purpose>_trial` entry in `BASE_PURPOSE` (`core/llm_gateway/purposes.py`); in the route `model_choices` and `trial_llm` (`web/routes/CLAUDE.md`).
- Fallback price for the estimate: `fallback_cost` in `core/llm_gateway/stats.py`.
- The prompt contains the word "JSON"; the model answer is parsed as data: every post or channel reference is checked against the input.
- The LLM call comes before own DB changes; a bad answer is retried at most `MAX_ATTEMPTS` times; a refusal is recorded so the paid call is not repeated every tick.
- Worker step: an entry in `LLM_STEPS` and `STEP_ROUTES` (`worker/main.py`), a per-tick work limit, a step-order test.
- `docs/architecture/llm-gateway.md`: the `max_tokens`, `purpose` and exception-reaction tables; `docs/architecture/worker-tick.md` for the step.

## 5. New prompt kind (`kind`)
- `PROMPT_KINDS` in `core/db/models.py` and a migration recreating `ck_prompts_kind`.
- File `prompts/<kind>_v1.md` with the word "JSON" and the answer shape; the answer is parsed in the module that calls the LLM (`prompts/CLAUDE.md`, `docs/architecture/prompts.md`).
- `KIND_LABELS` in `web/routes/prompts.py`: without a label `/prompts` shows no section.
- Usually together with recipe 4.

## 6. Admin page or section
- A router in `web/routes/`, included in `web/app.py` (`web/routes/CLAUDE.md`).
- Menu entry: `MENU` and `MENU_GROUPS` in `web/templating.py`, the path in `IMPLEMENTED` (`web/routes/pages.py`), else the stub covers it.
- Template (`web/templates/CLAUDE.md`): `{% import "_ui.html" as ui %}`, heading via `ui.page_header`, no `style="`, tables in `.table-wrap`; time via `local_dt`, money via `usd`.
- A list longer than 50 rows is paged, `page: Annotated[int, Query(ge=1, le=10_000)]`.
- Tests: a menu page gets into the smoke test by itself (`test_menu_page_renders`); add a detail page to `tests/test_web_ui.py`; own `client` like the neighbouring `tests/test_web_*.py`.
- A changing action works without `app.js`: a plain form (303) or HTMX (`HX-Redirect` or a `_*.html` partial); `Origin` check — `docs/architecture/admin-security.md`.

## 7. Paid admin action
- A plain `def`; LLM only via `LlmDep`; the call comes before DB changes.
- Price up front: `estimate_cost` in the page context, a `.paid` button with `hx-confirm` (`web/routes/CLAUDE.md`).
- `BudgetExceeded`, `PeakHoursDeferred`, `LLMError` → `session.rollback()` and 400 with the text (`docs/architecture/llm-gateway.md`).
- Budget-refusal test: 400 and nothing saved (sample: `tests/test_web_llm.py`, `test_check_over_budget_is_400_and_saves_nothing`).

## 8. New secret
- From the environment: a `SecretStr` field in `core/config.py`, a line in `.env.example`, the list in root `CLAUDE.md` Hard rules 2, the value in `_secret_values` (`core/worker_status.py`), a step in `docs/CHECKLIST.md`.
- From the DB: a `*_enc` column, written and read only via `core/secrets_box.py`; the column is added to `_TARGETS` in `core/secrets_rekey.py` (`docs/architecture/telegram.md`).
- The value reaches `redact` via `known_secrets` (`core/telegram_setup.py`) or `provider_secrets` (`core/llm_gateway/registry.py`) (`docs/architecture/system-state.md`).
- Templates get only the state "set / not set / unreadable"; the input field is `type="password"` without `value`.
- No secret in exception text or logs: where it may end up in someone else's error text, only the class name is written.
- A test that the value appears neither in the page response nor in `worker_status` (sample: `assert_no_secrets` in `tests/test_web_dev.py`).

## 9. MCP tool
- A function in `mcp_server/queries.py` (read-only, JSON-compatible answer, `limit` via `normalize_limit`) and a wrapper in `mcp_server/server.py` with a Russian description.
- The name in `TOOL_NAMES`; the tool count in `test_server_registers_thirteen_tools`.
- A new table in the query → `READER_TABLES`, then restart `web` (`docs/architecture/admin-security.md`).
- A test in `tests/test_mcp_queries.py`: data, empty result, "not found".

## 10. Dependency
- Only if the request explicitly allows it (root Hard rules 4).
- `pyproject.toml` and a pinned version in `constraints.txt`; imported in one module, recorded in its `CLAUDE.md` and in root `CLAUDE.md` Stack.
- Image rebuild: the dependency layer is rebuilt when these two files change (root Commands, also the `dev` profile).

## 11. Urgent notification
- The event in `EVENTS`, its page in `EVENT_PATH`, the check in `evaluate`, the "recovered" text in `RECOVERY_TEXTS` (`core/alerts.py`).
- The event signature `sig` must not change from tick to tick, else the message is sent every time.
- Text: 1–3 lines in Russian, no secrets.
- `docs/architecture/alerts.md`; a test in `tests/test_alerts.py` for `ok → bad`, repeat and `bad → ok`.

## 12. Environment variable
- A field in `core/config.py` (empty value = not set), a line in `.env.example`, the list in root `CLAUDE.md` Hard rules 2.
- The `mcp` container has no `env_file`: a variable it needs goes into the `environment` of the `mcp` service in `docker-compose.yml`.
- A secret → also recipe 8. Author step → `docs/CHECKLIST.md`; server → `docs/DEPLOY.md`.
