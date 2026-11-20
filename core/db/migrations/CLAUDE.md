# core/db/migrations — Alembic migrations, written by hand

Latest migration: `0026_channel_subscription.py`. What the 3 latest change (older: the file itself), idempotency indexes: `docs/architecture/migrations.md`.

## Rules
- New file `versions/NNNN_<what>.py`, `NNNN` = next after the latest; `revision = "NNNN"`, `down_revision` = the previous `revision` (no branches). Copy the newest file's header and style.
- `alembic revision` (`make revision`) writes a random `revision` and `Union[...]`: rename, use `str | None`.
- `downgrade` always exists and reverses `upgrade`; no silent data loss (rows → an allowed old status, delete only own keys).
- A settings key needed at once: `ON CONFLICT (key) DO NOTHING` (`0004_llm_usage.py`); a human edit is never overwritten.
- No app imports: copy the code (`migration_normalize` in `0019`).
- Partial indexes and `ix_posts_search` exist only here: `create_all` is never used.
- `env.py`: `Base.metadata`; URL from `sqlalchemy.url` (tests) or settings.

## Tests
`tests/test_models.py`: defaults, each CHECK and unique index, and a downgrade test on `temp_database()` (upgrade to previous, data, upgrade, downgrade, `head`), like `test_migration_0013_adds_cursor_columns_and_downgrades_to_0012`.
