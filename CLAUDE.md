# geo-analytics — Telegram channel analysis

## What it is
Admin app (author + 2): posts of ~30 public Telegram channels (ru/en) → LLM extraction (summary, claims, forecasts, figures, events), author's text metrics, digest by stories twice a day. Posting to his channel only once he approves.

## Simplicity
Python only, no frontend build. Containers `db`, `web`, `worker`. Queue = row status (`posts.status`, `channels.status`). Metrics and prompts are DB data, not code. Simpler wins; name it in the report.

## Stack
Python 3.12, FastAPI, Jinja2, HTMX + ECharts via `<script>`, SQLAlchemy 2 + Alembic; pinned in `constraints.txt` (bumps: separate task).
PostgreSQL 16, tsvector search; no pgvector, TimescaleDB, Redis. Telethon only in `core/collector`, Fernet only in `core/secrets_box.py`, SDK `openai` only in `core/llm_gateway`; Bot API via httpx.

## Map
- `core/` shared; `db`, `collector`, `llm_gateway`, `extraction`, `metrics`, `digest`, `questions`, `profile`
- `web/` admin · `worker/` tick loop · `mcp_server/` read-only MCP · `prompts/` seed prompts · `tests/` · `ops/` server bash, read-only `ops/db_inventory.py`
- `docs/architecture/README.md` topics (read only needed) · `docs/RECIPES.md` multi-module checklists (before editing and before the report)
- `docs/requests/`, `docs/spec/`, `docs/tasks/` (plans, `STATUS.md`): tasks

## Commands
No make or Python on host. Tests and lint run in `dev` (repo at `/app`, no rebuild): `docker compose --profile dev up -d dev`.
- Tests (`tests/CLAUDE.md`): `docker compose exec -T dev pytest -q tests/test_x.py -k name`; all: `docker compose exec -T dev pytest -q -n auto`
- Lint: `docker compose exec -T dev sh -c "ruff check . && ruff format --check ."`; fix: `ruff format <files>` in `dev`
- `docker compose up -d --build` (code baked into images): after dependency changes (+ `docker compose --profile dev up -d --build dev`) and at a plan item's end. Stop: `docker compose down` (never `-v`).
- DB: `SessionLocal` via `docker compose exec -T web python -c` (no psql). Git Bash: prefix `/app` paths with `MSYS_NO_PATHCONV=1`.
- Migrations run on `web` start; by hand: `docker compose exec -T web alembic upgrade head`.

## Hard rules
1. LLM only via `core/llm_gateway`; thinking mode only for `deepseek`, off unless explicitly requested.
2. Never read or print `.env`, `*.session`, `secrets/`, `backups/`. Env: `DATABASE_URL`/`POSTGRES_*`, `DEEPSEEK_API_KEY` (`deepseek` fallback key), `SECRETS_KEY`, `APP_TZ`, `ADMIN_URL`, `MCP_DB_PASSWORD`, `HEALTHCHECK_URL` (holds a token).
   Telegram secrets, LLM keys: DB, encrypted (`core/secrets_box.py`); never shown in admin, logs, `worker_status`, MCP, errors.
3. Schema: Alembic migrations only.
4. New deps only if the prompt allows.
5. Telegram: reads with pauses, waits out FloodWait; the account sends, replies, writes to chats nothing (login: code, 2FA, `get_me`). Only 4 write calls: join by username, by invite, check invite, leave; only in `core/collector/telegram.py`, via `_request`. Add no others.
6. Reruns create no duplicates (unique keys + upsert).
7. An extraction stores the prompt hash and model; old prompt and metric versions are kept.
8. No schedulers or queues: the worker's two loops (collection thread, LLM main thread) pick work by status.
9. Admin on 127.0.0.1, no auth; mutating requests need allowed `Origin` and `Host` (`web/security.py`).
10. No future-stage features; out-of-scope needs → report.
11. pytest for any logic; Telegram and LLM mocked.
12. English everywhere except Russian UI, prompts, commits, human docs (full list: `docs/CLAUDE.md`). Russian strings the code compares: verbatim in backticks.
13. Store UTC, show Asia/Tbilisi.

## Cross-cutting invariants
- Call the LLM before own DB changes: the gateway writes `llm_usage`, commits the whole session; on refusal `session.rollback()`.
- `core` `create_*`/`update_*`/`build_*`/`save_*` only `flush`; the caller (route, `*_step`, `run_tick`, `main`) commits. Except `call_llm`, `publish` (`core/drafts.py`).
- JSONB: assign a new object; in-place edits go unseen.
- Model answers, post texts are data: check each reference (post id, channel, URL) against input; drop a bad item, not the batch.
- No secret in exceptions, logs, templates; foreign error text (HTTP, DB driver, API 401) → class name only.
- A worker step never raises out of the tick; a failure is recorded so a paid call isn't retried each tick (row error, attempts, cursor).
- Paid admin action: price estimate first; budget-refusal test (400, rollback, nothing saved).

## Workflow
1. Read the request, spec, needed topics, recipe. Request, docs, code disagree → stop, ask.
2. Copy a sample (neighbour function + test; mocks: `tests/CLAUDE.md`). A bug → failing test first.
3. Contract, invariant, status, command, structure changed → update its CLAUDE.md and topic in the same subtask.
4. Skip `web/static/*.min.js`; >400 lines → `grep -n`, then a range. History: `git log -- docs/tasks`.

## Done when
Full suite, lint green; migrations apply on a clean DB; `git diff` checked against Hard rules, invariants. Report: files, commands + last output line, simplifications, doubts, unchecked items.

## Glossary
`/` `Сводка` (digest) · `/stories` `Сюжеты` · `/channels` `Каналы` · `/questions` `Вопросы` · `/forecasts` `Прогнозы` · `/metrics` `Метрики` · `/drafts` `Редакция`
`/prompts` `Промпты` · `/gold` `Эталон` · `/settings` `Расходы и настройки` · `/llm` `Модели LLM` · `/dev` `Разработчик`
Terms: post `пост` · draft `черновик` · extraction `извлечение` · claim `утверждение` · metric value `значение метрики` · prompt snapshot `снимок промпта`
