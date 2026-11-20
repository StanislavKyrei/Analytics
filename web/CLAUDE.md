# web — admin app: FastAPI + Jinja2 + HTMX, no frontend build

Routes: `web/routes/CLAUDE.md`; templates and UI: `web/templates/CLAUDE.md`; protection: `docs/architecture/admin-security.md`. What a page does — the topic of its module.

## Entry points
- `app.py`: routers, `/static`; on start only `sync_prompts_at_startup` (its error is logged, the app still starts). `security.py`; `templating.py` — the only `templates` (filters, menu, banners).
- `deps.py`: `SessionDep`, `SettingsDep`, `LlmDep`, `SenderDep`, `BotApiDep`, `TgLoginDep` (Telethon is imported on first use).

## Invariants
- Migrations and the `mcp_reader` role are run by the `web` command in `docker-compose.yml` (`alembic upgrade head`, `python -m mcp_server.db_role` (failure ignored), `uvicorn`), not by `app.py`: `uvicorn web.app:app` outside compose applies no migrations.
- No Telegram calls except on an explicit press: on `/dev` — login of an account that is not the active collector (web and worker never share a session), Bot API `getMe` on bot save, `getChat` + `getChatMember` on target check, a test message;
  on a draft — `POST /drafts/{draft_id}/publish` after `approve` (chat and token from the DB, not `.env`).
- Time is shown only via `local_dt` (root Hard rules 13), money via `usd`.
- `Добавить канал` only sets `channels.status = 'new'` (`core.collector.channels`; an invite link → `queue_invite_channel` in `core.collector.subscriptions`, invite encrypted, never echoed back; no Telethon); the worker does the rest.

## Traps
- `nav_counts`, `budget_meter`, `budget_banner`, `worker_banner` hit the DB on every page via `session_factory` and swallow errors (`{}` / `None`): a page never fails on them. `budget_banner(meter)` with a ready meter makes no query (`base.html` calls it so).

## Tests
`tests/test_web_*.py`, `tests/test_health.py`: `TestClient` on the real DB; fakes (`SimpleNamespace`) via `app.dependency_overrides[get_llm]`, `[get_sender]`, `[get_bot_api]`, `[get_tg_login]`, `[get_session]`; `web.templating.session_factory` is patched.
