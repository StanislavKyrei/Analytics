# core/collector — Telethon: channel resolve, history, polling, re-check, post storage, login

Client, FloodWait, tick codes, post upsert, origins, re-check, login: `docs/architecture/telegram.md`.

## Entry points
- `telegram.py`: the only `import telethon`; `TelegramCollector` (plain `dict`s), `make_client`, login calls.
- `worker_tasks.py`: `run_tick` (rebind, subscription loop, then reads); steps `resolve_step`, `quick_fetch_step`, `backfill_step`, `poll_step`, `recheck_step`.
- `store.py` (`save_posts`, `apply_text_change`), `origins.py` (`link_origins`), `channels.py` (queue, review, card; `pause_channel`, `resume_channel`, `archive_channel`, `unarchive_channel`, `history_finished`: flush, `ValueError` on a bad status), `accounts.py` (login state machine).
- `subscriptions.py` (no Telethon): `parse_channel_ref`, `queue_invite_channel`, `save_invite`/`read_invite` (`channel_invites`, `secrets_box`), `wants_subscription`, `mark_join`/`mark_leave` (also `channels.py`), `retry_subscription`, `SubscriptionFailed`, `ChannelRef`, `SUB_ERR_*`.
- `login.py`: fallback console login (`exec` without `-T`); `cli.py` `add-channel` only queues.

## Invariants
- Root Hard rules 5: exactly 4 write methods (`join_public`, `check_invite`, `join_invite`, `leave`, via `_write` → `_request`), no others. Telethon errors → `SubscriptionFailed`; invite hash never in logs, exceptions, results.
- Login calls bypass `_request`, read no channels, only for a non-active account; code and 2FA password never stored or logged.
- Every read and write goes through `TelegramCollector._request` (pause, FloodWait sleep/retry ≤ `FLOOD_WAIT_INLINE_MAX`, longer → `FloodWaitTooLong`). Bypassing it breaks root Hard rules 5.
- `FloodWaitTooLong` aborts the tick's collection, sets `settings.telegram_flood_until`; until then no requests. Network error or short FloodWait: channel rolled back, status unchanged.
- A private channel is read only when `joined` by the active account (`_readable`); `ChannelAccessLost` → subscription `error` `SUB_ERR_PRIVATE`. Subscription failures are logged by class name only (invite).
- Telethon only in `telegram.py` (web queues without it); pin in `pyproject.toml`, a version change is a separate task.
- `save_posts` upserts on `uq_posts_channel_msg`, only `flush`; new and text-changed posts → `link_origins`.
- Own post = `origin_post_id IS NULL`; a link points to the chain root, never recomputed.
- Session = encrypted string in `tg_accounts.session_enc`; worker reads no `TG_*`, no session file. `last_error` holds only `ERROR_*` texts, never exception text.
- `accounts.py`: `LoginError` → `last_error` flushed before re-raise; the caller commits.

## Traps
- `iter_history` counts `limit` in raw messages: a short batch is not the end.
- Cursors `last_msg_id`, `backfill_offset_id` move after saving: resume after a failure.
- `save_posts` dedups `tg_msg_id` in a batch (equal ids break `ON CONFLICT DO UPDATE`).
- `backfill_step` sets `active` by `UPDATE … WHERE status = 'backfill'`: an admin pause survives.
- `normalize` edited → also `migration_normalize` in `0019` (`core/db/CLAUDE.md`).

## Tests
`test_telegram.py`, `test_worker_tasks.py`, `test_store.py`, `test_origins.py`, `test_channels.py`, `test_subscriptions.py`, `test_login.py`, `test_accounts_login.py`. Telegram only as `FakeClient` (`tests/test_telegram.py`) plus a replaced `sleep`.

## See also
`core/telegram_setup.py` (`active_account`, `account_client_params`), `docs/architecture/statuses.md`, `docs/architecture/worker-tick.md`.
