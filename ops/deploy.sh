#!/usr/bin/env bash
# Deploy on the server: backup -> git pull --ff-only -> rebuild -> prune -> wait for /health.
# Does not read .env. Env: HEALTH_URL (default http://127.0.0.1:8000/health),
# plus the variables of ops/backup.sh (HC_BACKUP_URL, BACKUP_REMOTE, ...).
set -euo pipefail
cd "$(dirname "$0")/.."

HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8000/health}"
WAIT_SECONDS=90

echo "deploy: бэкап базы"
bash ops/backup.sh

echo "deploy: git pull --ff-only"
git pull --ff-only

echo "deploy: docker compose up -d --build"
docker compose up -d --build

echo "deploy: docker image prune -f"
docker image prune -f

echo "deploy: жду $HEALTH_URL до ${WAIT_SECONDS} с"
waited=0
while [ "$waited" -lt "$WAIT_SECONDS" ]; do
    if curl -fsS -m 5 -o /dev/null "$HEALTH_URL"; then
        echo "deploy: готово, админка отвечает"
        exit 0
    fi
    sleep 3
    waited=$((waited + 3))
done

echo "deploy: ОШИБКА: $HEALTH_URL не ответил за ${WAIT_SECONDS} с. Смотрите: docker compose ps; docker compose logs --tail=100 web" >&2
exit 1
