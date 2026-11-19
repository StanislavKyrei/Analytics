# ops — server bash (backup, restore check, deploy) and a read-only DB inventory

Cron, server use: `docs/DEPLOY.md` (sections 5, 8, 9).

## Entry points
`backup.sh`: `pg_dump` in `db` → `backups/geo-<UTC>.dump` → `rclone` unless `BACKUP_REMOTE` is empty → retention. `restore-check.sh`: latest dump → throwaway `postgres:16` → `pg_restore` → posts, 0 → exit 1. `deploy.sh`: backup → `git pull --ff-only` → `up -d --build` → prune → `/health`.
`ops/db_inventory.py` (`docker compose exec -T dev python -m ops.db_inventory`): `main(session_factory)` → `table_stats(session)` (rows, `pg_total_relation_size`, min/max of the first of `DATE_COLUMNS`) → plain text table, dates in `APP_TZ`.
Then `cleanup_candidates(session, now)` → `format_cleanup`, groups: `extractions` (non-current, referrers), `channels` (`rejected`, `paused`), `runs` (`metric_runs`, `gold_runs`, `llm_usage`; month = UTC month of `now`), `prompts` (by `kind`), `history` (`post_versions`, `digests`, `drafts`).

## Invariants
- `set -euo pipefail` (or `-Eeuo`); no `.env`: env as in the script header; `db` knows its password.
- Messages Russian, script-name prefix. `HC_*` URLs hold a token: unprinted, `curl -fsS -o /dev/null`.
- Failed step → `/fail` ping, exit ≠ 0; no good backup → no deploy.
- Container paths under `MSYS_NO_PATHCONV=1`.
- Variable, step, exit code changed → `docs/DEPLOY.md` too.
- `db_inventory.py`: `SET TRANSACTION READ ONLY` first, `SELECT` only, `rollback` at the end; counts, sizes, dates, statuses only: no text or secret columns, no channel names; identifiers via the dialect's `quote`; an error prints its class name only.

## Traps
Not on the dev PC unless the author says: pull, rebuild, DB dump upload.
`main` fails inside the `db` fixture (`SET TRANSACTION` after a savepoint): tests call `table_stats`, `cleanup_candidates` (numbers as a before/after `delta`); `main` gets a session factory on `migrated_db_url`.

## Tests
`docker compose exec -T dev bash -n ops/<name>.sh`; real runs: author. `tests/test_db_inventory.py`.
