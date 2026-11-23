# core/collector — Telethon: channel resolve, history, polling, re-check, post storage, login

Details: `docs/architecture/telegram.md`.

## Entry points
- `telegram.py`: the only `import telethon`; `TelegramCollector` (plain `dict`s), `make_client`, login calls.
- `worker_tasks.py`: `run_tick` (rebind, subscriptions, reads; `should_stop`, `heartbeat`, `clock`, `did_work`); `*_step`: resolve, quick_fetch, backfill, poll, recheck.
- `store.py` (`save_posts`, `apply_text_change`), `origins.py` (`link_origins`), `channels.py` (queue, review, card; `pause_channel`, `resume_channel`, `archive_channel`, `unarchive_channel`, `history_finished`: flush, `ValueError` on a bad status), `accounts.py` (login state machine).
- `subscriptions.py` (no Telethon): `parse_channel_ref`, `queue_invite_channel`, `save_invite`/`read_invite` (`channel_invites`, `secrets_box`), `wants_subscription`, `mark_join`/`mark_leave` (also `channels.py`), `retry_subscription`, `SubscriptionFailed`, `ChannelRef`, `SUB_ERR_*`.
- `login.py`: fallback console login (`exec` without `-T`); `cli.py` `add-channel` only queues.

## Invariants
- Hard rules 5: exactly 4 write methods (`join_public`, `check_invite`, `join_invite`, `leave`, via `_write` → `_request`). Telethon errors → `SubscriptionFailed`; invite hash never in logs, exceptions, results.
- Login calls bypass `_request`, read no channels, only for a non-active account; code and 2FA password never stored or logged.
- Hard rules 5: every read and write via `TelegramCollector._request` (shared limiter; short FloodWait delays all, long → `FloodWaitTooLong`); `self._client` nowhere else (static test).
- `FloodWaitTooLong` aborts the tick's collection (other jobs cancelled, rolled back), sets `settings.telegram_flood_until`; until then no requests. Network error, short FloodWait: failed step rolled back, status kept.
- A private channel is read only when `joined` by the active account (`_readable`); `ChannelAccessLost` → subscription `error` `SUB_ERR_PRIVATE`. Subscription failures are logged by class name only (invite).
- Telethon only in `telegram.py` (web queues without it); pin in `pyproject.toml`, bump = separate task.
- `save_posts` upserts on `uq_posts_channel_msg`, only `flush`; new and text-changed posts → `link_origins`.
- Own post = `origin_post_id IS NULL`; a link points to the chain root, never recomputed.
- Session = encrypted string in `tg_accounts.session_enc`; worker reads no `TG_*`, no session file. `last_error` holds only `ERROR_*` texts, never exception text.
- `accounts.py`: `LoginError` → `last_error` flushed before re-raise; the caller commits.

## Traps
- `iter_history` counts `limit` in raw messages: a short batch is not the end.
- Cursors `last_msg_id`, `backfill_offset_id` move after saving: resume after a failure.
- `save_posts` dedups `tg_msg_id` in a batch (equal ids break `ON CONFLICT DO UPDATE`).
- `backfill_step` sets `active` by `UPDATE … WHERE status = 'backfill'`; `_backfill` refreshes between batches: a pause survives, stops it.
- `normalize` edited → also `migration_normalize` in `0019` (`core/db/CLAUDE.md`).
- Channel jobs are parallel (own session, ≤ `collect_concurrency`): only `FloodWaitTooLong` leaves a job; tests on one session → `concurrency=1`.

## Tests
Table: `tests/CLAUDE.md`. Telegram: only `FakeClient` (`tests/test_telegram.py`), replaced `sleep`.

## See also
`core/telegram_setup.py` (`active_account`, `account_client_params`), `docs/architecture/statuses.md`, `docs/architecture/worker-tick.md`.
