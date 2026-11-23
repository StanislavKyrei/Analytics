# System state

At the end of every LLM tick the worker's main thread writes `settings.worker_status` (`llm_tick` → `record_status` → `build_status`/`write_status`, `core/worker_status.py`); the admin only reads it (`system_state` in `web/routes/settings.py`, `worker_banner` in `web/templating.py`).
It is the only writer: the collection thread hands over `telegram` and its pass error via `CollectState` (`docs/architecture/worker-tick.md`, Startup and loop).
Everything comes from DB tables, not from `.env`. No secret value gets into the status.

## Fields
- `ts` (ISO, UTC), `telegram`, `deepseek` (codes below), `posts_new`, `posts_error`, `last_error` (`step`, `text`, `at`).
- Set / not set only: `bot` (the DB has at least one bot), `urgent_chat`, `digest_chat` (a `notify_routes` route is set), `publish_chat` (a default `publish` target exists).
  An old status without these fields shows `не задан` until the next tick.
- `secrets_key_fallback` (`core.secrets_box.fallback_key_in_use`): `SECRETS_KEY` is empty and the key is derived from `POSTGRES_PASSWORD`.
  The admin shows the row `Ключ шифрования секретов`: tone `warn` with a text about `SECRETS_KEY` and rekeying; with an explicit key — `задан`; an old status without the field has no row.
  The worker also logs `log.warning` once at start (`warn_if_fallback_key`).
- `digest_expired_7d`: posts whose `MAX_AGE` window ended in the last `EXPIRED_WINDOW` (7 days) without a digest (`expired_without_digest`, `core/digest/input.py`).
  Counted: `done`, not `is_backfill`, current extraction without `skip`, `digest_id IS NULL`, `deleted_at IS NULL`, `origin_post_id IS NULL`, `created_at + MAX_AGE` in `[now - 7 days, now)`.
  The admin shows the row `Посты без сводки за 7 дней`, tone `warn` when > 0; an old status without the field has no row.
- Disk and DB: `disk_free_pct` (free, %, 1 decimal), `disk_free_gb` (GB, 1 decimal) — `shutil.disk_usage('/')` inside the worker container (`build_status(..., disk_usage=...)` is replaced in tests); `db_size_bytes` — `pg_database_size(current_database())`.
  A failed measurement gives `None`, the status is still written.
  The admin shows `Диск` (`свободно N% (M ГБ)`, `ok` at ≥ `DISK_FREE_MIN_PCT` = 15, below — tone `warn`) and `Размер базы` (MB/GB, plain tone); an old status without the fields (or with `None`) has no rows.
- Not a status field: the row `Ошибки подписки на каналы` (`_subscription_row`) is a live count of `channels.subscription = 'error'` on every page load (any age; the urgent alert waits 24 h, `alerts.md`).
  `0` — `ok`; N > 0 — tone `warn`, value `N — см. «Каналы» (/channels)`. Shown whenever the status exists, an old one too.

## Codes
- `telegram` — the code from `run_tick`: `ok`, `no_account`, `not_authorized`, `secret_unreadable`, `flood_wait` (pause until `telegram_flood_until`; not an urgent notification event).
  Admin hints for Telegram, the bot and the chats lead to `Разработчик` (`/dev`; `TELEGRAM_HINTS`, `FLAG_ROWS` in `web/routes/settings.py`).
- `deepseek` — the LLM state (the field name is kept): `no_key` — some model of `llm_routes` (`default` and the assigned ones) is not ready by `registry.model_ready` (no key, model or provider disabled; no `default` too);
  `rejected` — `auth_failed` during the tick; else `ok`. `_deepseek_code(settings, session, auth_failed)`; `no_key` wins over `rejected`.
- Labels: `TELEGRAM_LABELS`, `DEEPSEEK_LABELS` (`no_key` — `модель не готова (нет ключа или выключена)`); hints lead to `Модели LLM` (`/llm`); an unknown code is shown as is.

## Rules
- `redact(text, settings, extra=())` replaces with `***`, **before** cutting to `ERROR_TEXT_LIMIT` (300) characters (a cut secret cannot leak):
  `DEEPSEEK_API_KEY`, `POSTGRES_PASSWORD`, `MCP_DB_PASSWORD`, `SECRETS_KEY`, `HEALTHCHECK_URL`; derived secrets — the encryption key material `core.secrets_box.key_material` (also when derived from `POSTGRES_PASSWORD`),
  the `DATABASE_URL` password as is, via `quote(safe="")` and `quote_plus`, the `mcp_reader` role password (`reader_password`); and `extra`.
- `build_status` passes `extra=[*known_secrets(session), *provider_secrets(session)]`: `api_hash`, session strings, login states, bot tokens and channel invites from the DB; LLM provider keys (`registry.provider_secrets`); unreadable ones are skipped.
  `TG_API_HASH` and `BOT_TOKEN` from the environment are not redacted — nobody reads them.
- New secret from `.env` → add to `_secret_values`; a secret from the DB → to `known_secrets`.
- `last_error` lives until a new step error replaces it: a healthy tick doesn't clear it. Budget and peak errors don't go there.
- Banner `Воркер не работает` — when `parse_ts` returns no time (no status) or the last tick is older than `WORKER_STALE` (5 minutes). A failed status read shows no banner and doesn't break the page.
