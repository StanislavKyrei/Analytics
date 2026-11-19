# ops — server bash: backup, restore check, deploy

Cron, server use: `docs/DEPLOY.md` (sections 5, 8, 9).

## Entry points
`backup.sh`: `pg_dump` in `db` → `backups/geo-<UTC>.dump` → `rclone` unless `BACKUP_REMOTE` is empty → retention. `restore-check.sh`: latest dump → throwaway `postgres:16` → `pg_restore` → posts, 0 → exit 1. `deploy.sh`: backup → `git pull --ff-only` → `up -d --build` → prune → `/health`.

## Invariants
- `set -euo pipefail` (or `-Eeuo`); no `.env`: env as in the script header; `db` knows its password.
- Messages Russian, script-name prefix. `HC_*` URLs hold a token: unprinted, `curl -fsS -o /dev/null`.
- Failed step → `/fail` ping, exit ≠ 0; no good backup → no deploy.
- Container paths under `MSYS_NO_PATHCONV=1`.
- Variable, step, exit code changed → `docs/DEPLOY.md` too.

## Traps
Not on the dev PC unless the author says: pull, rebuild, DB dump upload.

## Tests
`docker compose exec -T dev bash -n ops/<name>.sh`; real runs: author.
