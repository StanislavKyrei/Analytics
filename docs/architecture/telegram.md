# Telegram: accounts, bots, targets, collector

Everything about Telegram lives in the database (`core/telegram_setup.py` — no Telethon, no network; no function commits). Secrets are ciphertext only (`core/secrets_box.py`), decrypted at the moment of use.

## Tables and rules
- Tables: `tg_accounts` (collector account: `api_hash_enc`, `session_enc`, `login_state_enc`; at most one `is_active`), `tg_bots` (`token_enc`), `tg_targets` (`kind` = `publish` / `notify`, `chat_id`, `bot_id`, `is_default`).
- `(kind, chat_id)` is unique; one default in the whole table (only for `publish`).
- Bot token format: `BOT_TOKEN_RE` (`\d+:[A-Za-z0-9_-]+`, ASCII, checked with `fullmatch`) in `core/telegram_setup.py`. The token goes into the Bot API URL path, so `/`, `?`, `..` and spaces are not allowed.
- `create_bot` with a bad format raises `SetupError` with `BOT_TOKEN_HINT` (`Токен бота должен иметь вид 123456:ABC…`; the value is not repeated). `POST /dev/bots` checks the format before `getMe` and answers 400.
- Import of a bad-format `BOT_TOKEN` from `.env` skips the bot (label `бот пропущен: неверный формат токена`, no Telegram request; chats without a bot are skipped too).
- A target is bound to a bot: `send_via_target` sends with the target's bot token; token unreadable (key changed) → `BotError` without the secret.
- Deletion: a bot referenced by a target can't be deleted (`SetupError` `Бот используется в канале «…»`); a target used in `settings.notify_routes` can't be deleted; the active account can't be deleted. Deleting a target doesn't break `drafts` (`target_id` → `NULL`).
- Default: the first `publish` target becomes default; when the default is deleted, the oldest remaining `publish` target takes it; no `publish` targets — no default.
- Routes `urgent` / `digest` live in `settings.notify_routes`; only a `notify` target can be chosen; route unset → `notify_target` = `None` (the notification is skipped).
- `known_secrets(session)` — all readable secrets for `redact`; unreadable ones are skipped.

## Encryption key and rekey
- Key: `SECRETS_KEY`; if empty — a key derived from `POSTGRES_PASSWORD` (fallback; the «Состояние системы» block on `/settings` warns about it).
- Re-encrypt from the fallback key to `SECRETS_KEY`: `python -m core.secrets_rekey` (`core/secrets_rekey.py`, `rekey_all`; `secrets_box.rekey_value` for one value).
- Order: 1) set `SECRETS_KEY` in `.env`; 2) `docker compose up -d` (containers get the new key; secrets are still read with the fallback key — login and bots may report an unreadable secret); 3) `docker compose exec -T web python -m core.secrets_rekey`.
- The command walks `tg_accounts.api_hash_enc`, `session_enc`, `login_state_enc`, `tg_bots.token_enc`, `channel_invites.invite_enc` (`_TARGETS`) in one transaction. A value already readable with the new key is left alone (rerun is safe).
- A value readable with neither key → everything rolled back, exit code 1, table and id named (values never printed). No `SECRETS_KEY` → exit code 1.
- Prints only counters: re-encrypted / already under the new key / empty. A chain "old `SECRETS_KEY` → new" is not supported. LLM provider keys are not in `_TARGETS`: they are re-entered on `/llm`.

## Import from `.env`
- `core/env_import.py`, at worker start, once (mark `settings.env_import` present → nothing). The mark and everything created are one transaction.
- `import_from_env(session, settings, *, get_me, session_from_file)` doesn't commit; `import_at_startup` opens its own session, commits and catches exceptions (on failure nothing is saved, the next start retries).
- `BOT_TOKEN` → bot `Бот из .env` (`username` via `getMe`, error → `NULL`); `NOTIFY_CHAT_ID` (with a bot) → `notify` target `Уведомления из .env` in both empty routes; `PUBLISH_CHAT_ID` (with a bot) → `publish` target `Канал из .env` (the first is default). Chat ids without a bot token are skipped.
- `TG_API_ID` + `TG_API_HASH` → account `Аккаунт из .env` without a phone: file `TG_SESSION_PATH` exists and is logged in → `session_enc` from `session_from_file`, `authorized`, active (if no active account yet); else `new`, not active, the file is not looked for again.
- After the import nobody reads `TG_*`, `BOT_TOKEN`, `NOTIFY_CHAT_ID`, `PUBLISH_CHAT_ID` (the `core/config.py` fields remain only for the import). The session file `/secrets/collector.session` is used only here; `core.collector.login` doesn't use it.

## Account login
- `core/collector/accounts.py` (no Telethon; sync, `asyncio.run` inside): `start_login` → `code_sent`, `submit_code` → `authorized` or `password_needed`, `submit_password` → `authorized`.
- Telegram calls come as `fns`: `send_code`, `sign_in_code`, `sign_in_password` from `core/collector/telegram.py`, fakes in tests.
- Only for a non-active account (else `SetupError`: the worker and web must not hold one session) with a phone (`Укажите телефон`).
- State between steps (`session`, `phone_code_hash`) is in `login_state_enc` (encrypted JSON); the code and the 2FA password are never stored or logged. Success writes `session_enc`, `me`, clears the state and `last_error`. Unreadable state resets to `new`.
- Login error: `last_error` = the `LoginError` text, flushed before re-raising — the caller must catch and commit. Status unchanged, except `CodeExpired` (→ `new`, state cleared).
- `LoginError`, `CodeExpired`, `LoginFloodWait` live in `core/collector/login_errors.py` (no Telethon); texts are Russian and never contain the Telethon message (`LoginFloodWait.seconds` — FloodWait).
- Main path: the «Разработчик» page (`/dev`). Fallback: `python -m core.collector.login` (`docker compose exec web python -m core.collector.login`, needs a terminal: `exec` without `-T`); the worker needn't stop; after login the account is made active on `/dev`.
- The console asks for label, api_id, api_hash (hidden), phone; finds the account by `normalize_phone(phone)` or creates it; updates api_id/api_hash/label; runs `start_login` → code → (password, hidden) and commits itself.
- Console limits: `MAX_ATTEMPTS` (3) for code and password; `CodeExpired` and FloodWait stop it; an active account is refused with `ACTIVE_ADVICE`. It never prints api_hash, code or password; on an unexpected failure only the exception class name.

## Collector client (`core/collector/telegram.py`)
- The only file with `import telethon` (`telethon>=1.42,<1.43` in `pyproject.toml`; the client API breaks between versions, a version change is a separate task).
- `TelegramCollector` (`get_channel_info`, `count_since`, `fetch_sample`, `iter_history`, `iter_new`, `fetch_by_ids`, `whoami`) returns plain `dict`s, not Telethon objects. The client and `sleep` are injected (that's how tests work).
- `make_client(api_id, api_hash, session_string="")` builds a string-session client without connecting; no file clients or console login in this file. `session_from_file` turns a file session into a string without connecting; `describe_me` → `Имя Фамилия (@username)` form.
- Read-only: the collector account sends nothing, joins nothing, replies to nothing; no write methods may be added. The only exception is login (`send_code`, `sign_in_code`, `sign_in_password` and their `get_me`): they bypass `_request` and read no channels. `whoami` is a read through `_request`.
- Every read goes through `TelegramCollector._request`: pause `request_pause_seconds` (via `request_pause`; in `run_tick` — `lambda: request_pause(session)`) before each request except the first of the collector session.
- `FloodWaitError` up to `FLOOD_WAIT_INLINE_MAX` (30 s): sleep `seconds + FLOOD_WAIT_EXTRA_SECONDS`, retry up to `MAX_FLOOD_RETRIES` (2), then re-raise. Longer: `FloodWaitTooLong(seconds)` at once, no sleep, no retry.
- Root Hard rules 5 ("wait the given time") is met either by a sleep inside the tick or by pausing all Telegram requests until `settings.telegram_flood_until`; bypassing `_request` breaks it.
- `normalize_message` also gives `edit_date`, `reply_to_msg_id`, `grouped_id`, `media_kind` (`photo`, `video`, `document`, `audio`, `voice`, `poll`, `webpage`, `other`; no media — `None`) and `reactions` (sum of `count`; none — `None`).
- `fetch_by_ids(username, ids)` (re-check): `{id: dict | None}`, `None` — message missing, empty or service. Ids in chunks of `RECHECK_CHUNK` (100), one `_request` per chunk; empty list — no requests; duplicate ids collapse.
- `iter_history` counts `limit` in raw messages and skips service ones: a short batch doesn't mean the history ended. `iter_new` yields oldest to newest.
- `count_since` is an approximation (`total - older_total` from `limit=0`, two requests); `fetch_sample` scans up to `SAMPLE_SCAN` messages. Both feed only the quick analysis and create no posts.

## Collection tick (`core/collector/worker_tasks.py`)
Tick order and limits: `docs/architecture/worker-tick.md`; channel statuses and transitions: `docs/architecture/statuses.md`.
- `run_tick(session_factory, collector_factory, now, force_poll, backfill_limit)` is called by `tick()` in `worker/main.py` without `settings`. `CollectorFactory = Callable[[ClientParams, pause], TelegramCollector]`.
- `worker/main.py` `_collector` builds `TelegramCollector(make_client(params.api_id, params.api_hash, params.session), pause=pause)`.
- Session: encrypted `StringSession` in `tg_accounts.session_enc`, not a file. On every tick `run_tick` takes `active_account`, decrypts `account_client_params` and passes `ClientParams` to the factory; the worker reads neither `TG_*` nor a session file.
- `TickResult.telegram` codes, checked in this order: `no_account` (no active one); `not_authorized` (status not `authorized` or no session — no connection; or the server rejected the session on connect — then the account → `error`); `secret_unreadable` (decryption failed, account → `error`).
- Then `flood_wait` (`telegram_flood_until` in the future: `TickResult(0, 0, 0, 0, "flood_wait")`, no collector, no requests; an unreadable key value is ignored); then "no work"; `ok` (also when there was no work and no connection).
- A successful connect writes `last_check_at` and `me` (if empty — `whoami`; a `whoami` failure doesn't stop the tick). Without an active authorized account `run_tick` skips Telegram and warns once per process.
- `tg_accounts.last_error` holds only fixed Russian texts (`ERROR_NOT_AUTHORIZED`, `ERROR_SECRET_UNREADABLE`), never exception text.
- An account in `error` stays active: the collector doesn't connect and the `telegram` event holds until a person activates another account or disables this one.
- Per-channel steps: `resolve_step` (`new` → `backfill`), `quick_fetch_step` (`new` → `review`, writes `channels.quick` read by `core/profile/quick.py`), `_reject` in `_fetch_info` (`new` → `rejected`), `backfill_step` (`backfill` → `active`), `poll_step`, `recheck_step`.
- `approve_review` / `reject_review` are in `core/collector/channels.py`. Pause and resume are done by the admin, not this folder.
- `backfill_step` moves `backfill_offset_id` and ends only on an empty batch or when the oldest message is older than `backfill_since` (older posts aren't saved); a finished channel gets `last_recheck_at = now`.
- `backfill_step` switches to `active` by a conditional `UPDATE … WHERE status = 'backfill'` with `refresh`: an admin pause mid-batch isn't overwritten, batch cursors are kept.
- `poll_step` moves `last_msg_id` after saving. Both cursors let collection resume after a failure.
- A network error or short FloodWait in a step doesn't change status: `run_tick` rolls the channel back, counts `errors`, other channels go on, retry next tick.
- `FloodWaitTooLong` (re-raised in the four channel loops and in `_record_connection`, not a channel error) aborts the tick's collection: rollback, `settings.telegram_flood_until = now + seconds + 5 s` (`FLOOD_UNTIL_MARGIN_SECONDS`), `TickResult.telegram = "flood_wait"`.
- LLM steps, digest and notifications don't depend on Telegram flood waits.
- Re-check: `recheck_step(session, collector, channel, now) -> int`. Posts of the channel with `date >= now - recheck_window(session)` (`recheck_window_days`, 3) and `deleted_at IS NULL` go to `fetch_by_ids`.
- Found → `views`, `forwards`, `reactions` and text via `apply_text_change`; missing (`None`) → `deleted_at = now` (the row stays and is not asked again). Sets `channel.last_recheck_at = now`; returns the number of posts asked (`TickResult.rechecked`).
- `run_tick` runs re-check in a separate loop after polling, for `active` channels with empty `last_recheck_at` or older than `recheck_interval(session)` (`recheck_interval_hours`, 24); such channels count as work.
- Re-check failure (channel error or `FloodWaitTooLong`) → as in `poll_step`: rollback, `last_recheck_at` not moved. Re-check doesn't call `link_origins`.

## Saving posts (`core/collector/store.py`)
- `save_posts`: `INSERT … ON CONFLICT` on `uq_posts_channel_msg`; only `flush` — `run_tick` commits.
- On conflict it updates `text`, `text_hash`, `edit_date`, `views`, `forwards`, `reply_to_msg_id`, `grouped_id`, `media_kind`, `reactions`.
- `save_posts` dedups `tg_msg_id` within a batch (two equal ids in one `INSERT` break `ON CONFLICT DO UPDATE`); new rows counted by `xmax = 0`.
- Before the upsert the batch's existing posts are read; each with a different `text_hash` goes through `apply_text_change` (version, `text_changed_at`); repeating the same text adds no versions. `error` is not reset; `skipped` with new text → `new`.
- `apply_text_change(session, post, new_text, edit_date, now) -> bool` (shared with re-check): another `text_hash` → `PostVersion` with the old text and `edit_date`, new text, `text_changed_at`.
- `done` with similarity below `TEXT_CHANGE_THRESHOLD` (95, `fuzz.ratio` on normalized texts) → `new` and re-extracted (the old extraction stays in `extractions`); a small edit stays `done`. Case, quotes and spaces don't count as an edit.
- `text_hash(text)` — sha256 of `normalize(text)` (`core/extraction/quotes.py`); empty after normalization → `None`. `post_url` builds the post link.
- After the upsert, inserted and text-changed posts go to `link_origins` (the returned count of new rows doesn't change).

## Origins (`core/collector/origins.py`)
- `link_origins(session, post_ids) -> int` (no Telethon) links forwards and repeats to the original (`posts.origin_post_id`); returns the number of posts whose link appeared or moved. Only `flush`; idempotent (rerun → 0).
- Batch queries (five `UPDATE … RETURNING` per batch), not per post.
- **Own post = `origin_post_id IS NULL`** (other modules rely on this definition).
- Rules as in migration `0020`. (a) `fwd_from_chat_id = channels.tg_id` and `fwd_from_msg_id = posts.tg_msg_id` (both the bare Telethon channel id: `entity.id` and `fwd_from.from_id.channel_id`, compared directly).
- In (a) the original is strictly earlier by `(date, id)`, so two mutual forwards can't form a cycle.
- (b) Posts without (a) and `len(btrim(text)) >= ORIGIN_MIN_TEXT` (200): the earliest post of ANOTHER channel with the same `text_hash`, `0 < date - original date <= ORIGIN_WINDOW` (7 days).
- A post is never its own original nor an original of a post of its own channel. A link always leads to the chain root (the original's `origin_post_id` if set, else the original); no cycles.
- Both directions: a new post looks for its original, and not-yet-linked repeats collected before the original (history goes newest to oldest) attach to it when it is saved; posts pointing at a post that just got its own `origin_post_id` move to the new root.
- A post already linked is not recomputed, even after a large text edit. Deleted posts (`deleted_at`) are not excluded as originals: the original may have been deleted later, the link stays.

## Channel queue (`core/collector/channels.py`)
- `queue_channel` (no Telegram), `approve_review` / `reject_review`, `update_card` (roles, school and `side_code` checked against `settings.roles` / `schools` / `sides`; unknown → `ValueError` before any change), `request_pause`, `subtract_months`.
- Called by the admin (`web/routes/channels.py`) and `core/collector/cli.py` (`add-channel` only queues).
- `channels.py` never imports `core.collector.telegram`: web queues channels without Telethon.
- `queue_channel` uses `session.begin_nested()` and catches `IntegrityError`: of two racing adds the loser hits the unique index, no duplicate.

## Admin page `/dev` (`web/routes/dev.py`)
- Accounts and login, bots, targets, notification routes, checks and test messages; Telegram is called only by these buttons. Secrets on the page — `docs/architecture/admin-security.md`.
- Tables show at most 50 rows without paging; on overflow — the label `Показаны первые 50`.
- `account_views` puts a label, not the status code, into `status`; `_dev_accounts.html` derives the code from `can_activate`, `can_disable`, `login_step` and only then takes the tone via `status_badge`. Changing account statuses → check the template.
