# core/db — SQLAlchemy models, session, settings access

Migrations: `core/db/migrations/CLAUDE.md`; table of the 3 latest, keys and FKs: `docs/architecture/migrations.md`.

## Entry points
- `models.py`: all tables; allowed values in tuple constants (`CHANNEL_STATUSES`, `POST_STATUSES`, …); `Base` in `base.py`.
- `session.py`: `engine`, `SessionLocal` (`expire_on_commit=False`), `db_is_up()`. Web gets a session via `web/deps.py`; the worker gets `SessionLocal` in `worker/main.py`.
- `settings.py`: `get_setting(session, key, default)`, `set_setting` — the only access to table `settings`; `set_setting` never commits. Keys: `docs/architecture/settings.md`.

## Invariants
- A model in `models.py` changes in the same subtask as its migration: tests build the schema from migrations, so a mismatch goes unnoticed.
- Time: `DateTime(timezone=True)`, UTC; `created_at` = `server_default=func.now()`. Display time zone is the view layer's job.
- Idempotency rests on unique keys, often partial (`uq_*`); writers upsert or `ON CONFLICT DO NOTHING` on them. New idempotent write → its key plus a row in the theme's Idempotency indexes.
- History tables have FKs without cascade; deleting a target, model or root post uses `SET NULL`; a bot with targets or a provider with models is `RESTRICT`.

## Traps
- `posts.search`: computed persisted tsvector (`SEARCH_EXPR`); never written, absent from `INSERT`.
- Allowed values live twice: the constant in `models.py` and the `ck_*` CHECK in a migration. New value → both (`docs/RECIPES.md` 2).
- `posts.text_hash` = sha256 of `normalize(text)` (`text_hash()` in `core/collector/store.py`), NULL for empty; `0019` has a copy `migration_normalize`. Edit `normalize` → edit the copy (`test_migration_0019_text_hash_matches_store`).
- `posts.origin_post_id` always points to the root original; the original's own is NULL.
- `mcp_reader` reads only `READER_TABLES` (`mcp_server/db_role.py`), granted on each `web` start, no `GRANT` in migrations. A new table is closed to MCP; tables with secrets never go there.

## Tests
`tests/test_models.py` (constraints, indexes, migrations; `grep -n "def test_"`), `tests/test_settings_store.py`. Fixtures `db`, `migrated_db_url`, `temp_database`: `tests/CLAUDE.md`.
