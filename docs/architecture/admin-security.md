# Admin and MCP protection

There is no auth (root Hard rules 9), so a foreign page in the author's browser must not change data (`web/security.py`, wired in `web/app.py`).
Rules for editing routes and templates — `web/routes/CLAUDE.md`, `web/templates/CLAUDE.md`.

## Host, Origin, headers
- `Host` — `TrustedHostMiddleware` (outer): the host of `ADMIN_URL`, `127.0.0.1`, `localhost`, `testserver` (`allowed_hosts`, `LOCAL_HOSTS`); otherwise 400. Protects against DNS rebinding.
- `OriginCheckMiddleware` (inner): for methods other than GET/HEAD/OPTIONS the `Origin` must be in `allowed_origins` (`ADMIN_URL` without the path, `http://127.0.0.1:8000`, `http://localhost:8000`), otherwise 403.
  `Origin: null` — 403 too. No `Origin`, but `Sec-Fetch-Site` not `same-origin`/`none` — 403. The 403 is plain text (`FORBIDDEN_TEXT`), no template.
- Neither header (curl, healthcheck, TestClient) — the request passes: a browser always sends them.
- Every response gets `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin` (`SECURITY_HEADERS`).
- A new admin host or port → change `ADMIN_URL`; never bypass the check. No login, sessions or CSRF tokens, and none are needed.

## Listen address
- Access only from `127.0.0.1`: `docker-compose.yml` publishes `127.0.0.1:8000:8000`, while `uvicorn` inside the container listens on `0.0.0.0`.
  So `ports:` is what keeps the admin local: never drop `127.0.0.1:` when editing compose.

## Secrets on pages
- `/dev` (`web/routes/dev.py`): api_hash, session, bot tokens and login state never reach templates — only "set / not set", `@username`, `me`, a masked phone.
  An unreadable secret is detected by a trial decryption (`SecretUnreadable`), whose result is thrown away.
- `/llm` (`web/routes/llm.py`): a provider key is shown only as a state — `задан` / `нет` / `не читается — введите заново` (trial decryption via `registry.provider_api_key`, result thrown away) /
  `из окружения` (`kind=deepseek` without a key in the DB while `DEEPSEEK_API_KEY` is set).
- The key field is `<input type="password" autocomplete="off">` without `value`; on a form error the key is not sent back (the other fields are).

## Tests
`tests/test_web_security.py` (`Origin`, `Host`, response headers); secrets on pages — `tests/test_web_dev.py` (`assert_no_secrets`), `tests/test_web_llm.py`.

## MCP server: read-only role
Editing rules — `mcp_server/CLAUDE.md`.
- Launch: `.mcp.json` → `docker compose --profile tools run --rm -T mcp`; the `mcp` service lives in profile `tools` and starts only on request. `python -m mcp_server` → `server.main` (stdio).
- `mcp` environment: no `env_file`; only `DATABASE_URL` (`postgresql+psycopg://mcp_reader@db:5432/${POSTGRES_DB}`, no owner password), `MCP_DB_PASSWORD`, `APP_TZ`.
  `MCP_DB_PASSWORD` is required there: the container has no `POSTGRES_PASSWORD`. Without it `server.main` logs `NO_PASSWORD_MESSAGE` to stderr and exits with code 1, no traceback.
- Read-only is enforced by the DB role, not by code: `mcp_reader` has only `SELECT` and only on `db_role.READER_TABLES`
  (`channels`, `posts`, `extractions`, `forecasts`, `metrics`, `metric_values`, `digests`, `stories`, `story_posts`, `theses`, `thesis_claims`, `questions`, `question_edges`).
- Everything else is closed (`tg_accounts`, `tg_bots`, `tg_targets`, `channel_invites`, `settings`, `llm_usage`, `prompts`, `alembic_version`, …): on every run `ensure_reader_role` does `ALTER DEFAULT PRIVILEGES … REVOKE ALL`, `REVOKE ALL ON ALL TABLES`,
  then `GRANT SELECT` on each existing table of `READER_TABLES`. No default privileges: a table created later is not readable.
  `channel_invites` (invite hashes of private channels, encrypted) is a separate table so that MCP, which reads `channels` whole, never sees them.
  A query on a new table → add it to `READER_TABLES` (check model imports in `mcp_server/queries.py`, `core/forecasts.py`, `core/metrics/aggregate.py`) and restart `web`.
- `default_session_factory` builds its own engine via `reader_url`: host, port and database from `DATABASE_URL`, user and password its own.
- `db_role.py` runs from the `web` command in `docker-compose.yml` after migrations (`python -m mcp_server.db_role || true`); idempotent, can be run by hand.
  `mcp` depends only on `db`, not on `web`: if `web` never started there is no role and connecting fails; a `db_role` failure in `web` is ignored and shows up only in MCP.
- Password (`reader_password`): `MCP_DB_PASSWORD`, else HMAC of `POSTGRES_PASSWORD` (works only in `web`); empty → `ValueError`. The role password is updated on every `web` start: after changing `MCP_DB_PASSWORD` or `POSTGRES_PASSWORD` restart `web`.
  `db_role.main` prints only the DB error class name (the text may hold the password).
- `setup_logging` sets loggers `httpx` and `httpcore` to WARNING: their INFO lines carry the URL (with a bot token in Bot API) — test `test_setup_logging_keeps_bot_token_out_of_logs`; nothing goes to stdout — `test_import_prints_nothing_to_stdout`.
- `INSTRUCTIONS` marks post, extraction and digest texts as untrusted data from foreign channels, not instructions (test `test_instructions_mark_texts_as_untrusted_data`); new tools must not present such texts as commands.

## MCP tools
- Output is JSON-ready: dates as strings in `app_tz`, long texts cut by `clip` to `TEXT_LIMIT`. `limit`: default `DEFAULT_LIMIT` = 20, max `MAX_LIMIT` = 100 (`normalize_limit`).
- Channel = numeric id or username (`resolve_channel`); a rejected channel with the same name loses to a live one. Period = calendar days in `app_tz`, `date_to` inclusive.
- Metrics — current version only (`MetricValue.metric_version == Metric.version`); forecasts — only of current extractions or with an outcome. Aggregates — `aggregate_rows` / `aggregate_months` (`core/metrics/aggregate.py`), the formula is not duplicated.
- Stories and questions are read by pure `core` functions that do not import `core.db.session`: `story_list`, `story_detail`, `thesis_matrix` (`core/digest/stories.py`), `question_rows`, `question_stats` (`core/questions/stats.py`), `adjusted` (`core/questions/store.py`).
  Consensus, spread, matrix and story activity (`STORY_ACTIVE_DAYS`) are not recomputed in MCP.
- `list_stories` — active stories; `get_story` — feed by digests and the "channel × thesis" matrix (a cell without a post URL → `url: null`; the internal admin link is never returned).
- `list_questions` — not merged questions with their own visible forecast (`status` open/due/resolved, `sort` deadline/disputed; bad value → `ValueError`).
- `get_question` — forecasts by channel (`adjusted` with polarity; `position` = last forecast of the channel's own post; reposts marked `repost`) and edges not `rejected` (`direction` out/in); a merged question comes with `merged_into_id`.

## MCP tests
`tests/test_mcp_queries.py` (queries on a real DB), `tests/test_mcp_role.py` (role reads only `READER_TABLES` and never writes; a new table is closed; every query of `queries.py` works under the role; password; idempotency),
`tests/test_mcp_server.py` (tools, schema, session closed, role in the factory, no stdout).
