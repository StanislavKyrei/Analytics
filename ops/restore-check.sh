#!/usr/bin/env bash
# Restore check: latest backups/geo-*.dump -> throwaway postgres:16 container
# -> pg_restore -> count posts. Does not read .env.
# Env: HC_RESTORE_URL (optional ping).
set -Eeuo pipefail
cd "$(dirname "$0")/.."

# Git Bash on Windows must not rewrite container paths; harmless on Linux.
export MSYS_NO_PATHCONV=1

HC_RESTORE_URL="${HC_RESTORE_URL:-}"
name="geo-restore-check-$$"
started=0

ping_hc() {
    [ -n "$HC_RESTORE_URL" ] || return 0
    curl -fsS -m 10 --retry 3 -o /dev/null "${HC_RESTORE_URL}${1:-}" || true
}

cleanup() {
    rc=$?
    trap - EXIT
    if [ "$started" = 1 ]; then
        docker rm -f "$name" >/dev/null 2>&1 || true
    fi
    if [ "$rc" -ne 0 ]; then
        echo "restore-check: ОШИБКА" >&2
        ping_hc /fail
    fi
    exit "$rc"
}
trap cleanup EXIT

ping_hc /start

dump="$(ls -1 backups/geo-*.dump 2>/dev/null | sort | tail -n 1 || true)"
if [ -z "$dump" ]; then
    echo "restore-check: нет файлов backups/geo-*.dump" >&2
    exit 1
fi
echo "restore-check: проверяю $dump"

password="$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')"
started=1
docker run -d --rm --name "$name" -e POSTGRES_PASSWORD="$password" postgres:16 >/dev/null

# -h 127.0.0.1: the init-time server listens on the socket only, so this waits for the real one.
ready=0
for _ in $(seq 1 60); do
    if docker exec "$name" pg_isready -h 127.0.0.1 -U postgres >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep 1
done
if [ "$ready" != 1 ]; then
    echo "restore-check: временная база не поднялась за 60 с" >&2
    exit 1
fi

docker cp "$dump" "$name:/tmp/restore.dump"
docker exec "$name" pg_restore -U postgres --no-owner --no-privileges -d postgres /tmp/restore.dump

posts="$(docker exec "$name" psql -U postgres -d postgres -Atc 'SELECT count(*) FROM posts')"
echo "restore-check: постов в восстановленной базе: $posts"
if [ "${posts:-0}" -le 0 ]; then
    echo "restore-check: в восстановленной базе нет постов" >&2
    exit 1
fi

ping_hc
echo "restore-check: готово"
