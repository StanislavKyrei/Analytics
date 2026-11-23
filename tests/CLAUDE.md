# tests — pytest, real PostgreSQL; Telegram, LLM, Bot API faked

## Entry points
- `tests/conftest.py`: `migrated_db_url` (temp DB per process, migrated); `db` (per test; `commit()` = savepoint, all rolled back); `committed_factory` (real commits, 2nd temp DB; teardown: `TRUNCATE tg_accounts, channels … CASCADE`, `settings` restored).
- `tests/dbutil.py`: `temp_database()` (empty `geo_test_<hex>`, dropped `WITH (FORCE)`), `alembic_config(url)`.

| Module | Tests |
|---|---|
| `core/llm_gateway/`, `core/extraction/` | `test_llm_*.py`; `test_extraction_*.py`, `test_prefilter.py`, `test_quotes.py` |
| `core/db/` | `test_models.py`, `test_settings_store.py` |
| `core/collector/` | `test_telegram.py`, `test_channels.py`, `test_subscriptions.py`, `test_store.py`, `test_origins.py`, `test_*login.py`, `test_worker_tasks.py`, `test_env_import.py` |
| `core/` packages | `test_metric_*.py`, `test_digest_*.py`, `test_profile*.py`, `test_questions_*.py` |
| `core/*.py` | `test_prompts.py`, `test_config.py`, `test_bot.py`, `test_topics.py`, `test_drafts.py`, `test_forecasts.py`, `test_worker_status.py`, `test_secrets_*.py`, `test_telegram_setup.py`, `test_alerts.py` |
| `ops/` | `test_db_inventory.py` |
| `worker/` | `test_worker_health.py`, `test_worker_status.py`; step order `test_profile_quick.py`; digest-side steps `test_digest_schedule.py` |
| `web/`, `mcp_server/`, docs | `test_web_*.py`, `test_health.py`; `test_mcp_*.py`; `test_docs.py` (`docs/CLAUDE.md`) |

## Mock samples
- LLM SDK: `FakeClient`, `make_response`, `sleep=pauses.append` — `tests/test_llm_client.py::test_retry_then_success_on_third_attempt`.
- `call_llm` consumer: `FakeLLM` (queued answers or exceptions) — `tests/test_extraction_step.py::test_batch_has_posts_of_one_channel`.
- Telethon: `FakeClient` — `tests/test_telegram.py::test_get_channel_info`.
- Bot API: `httpx.MockTransport` — `tests/test_bot.py::test_send_message_returns_message_id_and_builds_request`; web: `FakeSender` (`get_sender`) — `tests/test_web_drafts.py::test_publish_approved`.
- `tests/test_web_dev.py`: `FakeBotApi`, `FakeTgLogin` (`calls`: none if account active), `assert_no_secrets` (no code, 2FA password).

## Invariants
- Schema via migrations, never `create_all`. No network; working DB untouched: only `db`, `temp_database()`.

## Traps
- Own-session code misses `db`: `session_factory` → `lambda: nullcontext(db)` (`test_channels.py`); parallel sessions → `committed_factory`; close them (`TRUNCATE` waits).
- No shared web client: copy `client` of a `test_web_*.py` (`dependency_overrides`, `web.templating.session_factory`, `.clear()`).
- Migration tests: `temp_database()`, never downgrade the shared DB (`tests/test_models.py::test_migration_0011_downgrades_to_0010`).
- Roles are cluster-wide: `reader_role` (`test_mcp_role.py`) drops its temp role.

## See also
`core/llm_gateway/CLAUDE.md` (`FakeLLM`), `web/CLAUDE.md` (overridable `web/deps.py`).
