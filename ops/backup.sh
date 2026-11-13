#!/usr/bin/env bash
# Database backup: pg_dump inside the db container -> backups/geo-<UTC>.dump
# -> optional rclone upload -> retention cleanup. Does not read .env.
# Env: HC_BACKUP_URL (optional ping), BACKUP_REMOTE (default remote:geo-backups/,
# empty value skips the upload), KEEP_LOCAL_DAYS=7, KEEP_REMOTE_DAYS=60.
set -Eeuo pipefail
cd "$(dirname "$0")/.."

# Git Bash on Windows must not rewrite container paths; harmless on Linux.
export MSYS_NO_PATHCONV=1

HC_BACKUP_URL="${HC_BACKUP_URL:-}"
BACKUP_REMOTE="${BACKUP_REMOTE-remote:geo-backups/}"
KEEP_LOCAL_DAYS="${KEEP_LOCAL_DAYS:-7}"
KEEP_REMOTE_DAYS="${KEEP_REMOTE_DAYS:-60}"

ping_hc() {
    [ -n "$HC_BACKUP_URL" ] || return 0
    curl -fsS -m 10 --retry 3 -o /dev/null "${HC_BACKUP_URL}${1:-}" || true
}

on_error() {
    echo "backup: ОШИБКА" >&2
    ping_hc /fail
    exit 1
}
trap on_error ERR

ping_hc /start

mkdir -p backups
file="backups/geo-$(date -u +%Y%m%dT%H%M%SZ).dump"

docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f /tmp/geo.dump'
docker compose cp db:/tmp/geo.dump "$file"
docker compose exec -T db rm -f /tmp/geo.dump

if [ ! -s "$file" ]; then
    echo "backup: файл $file пустой или не создан" >&2
    rm -f "$file"
    false
fi
echo "backup: создан $file ($(wc -c <"$file") байт)"

if [ -n "$BACKUP_REMOTE" ]; then
    rclone copy "$file" "$BACKUP_REMOTE"
    rclone delete "$BACKUP_REMOTE" --include 'geo-*.dump' --min-age "${KEEP_REMOTE_DAYS}d"
    echo "backup: загружен в $BACKUP_REMOTE"
else
    echo "backup: BACKUP_REMOTE пуст, загрузка во внешнее хранилище пропущена"
fi

find backups -name 'geo-*.dump' -mtime +"$KEEP_LOCAL_DAYS" -delete

ping_hc
echo "backup: готово"
