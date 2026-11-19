# Digests and stories

Details of `core/digest/`; the folder `CLAUDE.md` keeps only the rules for editing code.
Reactions of these steps to the other gateway exceptions: `docs/architecture/llm-gateway.md`.

## Digest: schedule and retries (`core/digest/schedule.py`)
- Slots: `settings.digest_times` (`HH:MM` in local `APP_TZ`; compared and stored in UTC); junk strings are skipped. `due_slot` (pure) returns only the latest passed slot not older than `SLOT_LOOKBACK` (48 h): slots missed during downtime give one digest.
- A slot is closed by any digest with `created_at` not earlier than the slot, a manual `POST /digests/build` too: pressing the button a minute before a slot skips it. `last_digest_error` returns `None` for a closed slot.
- `digest_step` (step `digest` in `LLM_STEPS`, `worker/main.py`) builds at most one digest per tick. No posts → no LLM call, no record, no notification; the slot stays open up to 48 h and is checked again every tick.
- Failures: `DigestFailed` and `LLMRejected` are written to `settings.digest_attempts` (`slot`, `count`, `last_at`, `error` up to `ERROR_MAX` 500 chars), not raised. Up to `MAX_DIGEST_ATTEMPTS` (3) per slot with a `DIGEST_RETRY_PAUSE` (15 min) pause; then the slot is left alone.
- The record is bound to the slot: a new slot starts from zero, success resets it, junk in it reads as "no attempts". Budget, peak-hours, auth and network errors propagate and are not counted.
- Attempts are counted by `digest_step`, not `build_digest`: a manual build does not touch them. One failed attempt = up to 2 paid calls (`MAX_ATTEMPTS` in `build.py`), a slot = up to 3 attempts = up to 6 calls.
- Notification: the digest is committed before sending (a bot failure does not lose it) and after the lock is released. `send_via_target(session, notify_target(session, "digest"), format_notification(...))`: chat and bot come from route `digest` in `settings.notify_routes`.
- No `digest` route → skipped with `log.info`; `BotError` (an unreadable bot token too) → warning, `sent_at` stays `NULL`, never retried. A manual build does not notify.

## Digest: input (`core/digest/input.py`)
- `collect_input` returns `(data, ids, left)`: model input, ids of the posts sent to the model, count of posts left over. The only post↔digest link is `posts.digest_id`.
- A post waits for a digest if it is `done`, not `is_backfill`, its current extraction is not `skip`, `digest_id IS NULL`, `deleted_at IS NULL` (not deleted in Telegram), `origin_post_id IS NULL` (own posts only: a repost of a post in the base never gets `digest_id`),
  its channel is not idle (`CHANNEL_IDLE_STATUSES`: paused, archived, rejected) and `posts.created_at` (collection time, not `posts.date`) is within `MAX_AGE` (72 h).
- `expired_without_digest` (status field `digest_expired_7d`): posts that left the `MAX_AGE` window without a digest within `EXPIRED_WINDOW` (7 days).
- `expired_without_digest` has the same `deleted_at`, `origin_post_id` and idle-channel conditions: one "post waits" rule in both places. `estimate_input_posts` (digests page counter) goes through `collect_input`.
- At most `MAX_POSTS` (400) newest by `posts.date` go to the model and get `digest_id`; the rest wait for the next digest while within `MAX_AGE`. `content["left_posts"]` = posts left (missing in old digests, read as 0), `content["input_posts"]` = posts sent.
- The digest page shows `Ждут следующей сводки: N` when N > 0.
- A late-collected post goes to the nearest digest; a post older than `MAX_AGE` (also one cut by `MAX_POSTS` that consecutive digests did not pick up) never does.
- Only claims and events with `quote_ok is True` go to the model.
- A post element has `"forwarded": true` only for a forward from a channel outside the base (`fwd_from_chat_id IS NOT NULL`, `origin_post_id IS NULL`); others lack the key. `channels[id]` has `title`, `role`, `side_code`, `school` (`None` if unset).
- Trial (`digest=`) takes the posts of that digest by `digest_id`, without waiting rules, `MAX_AGE`, `deleted_at`, repost or channel-status filters, so it never sees left-over posts. A post already in a digest stays there after deletion in Telegram.
- `period_for` and `period_from`/`period_to` are for display only; selection never uses the period. Re-extraction (`save_results` in `core/extraction/run.py`) does not reset `digest_id`: a post never goes to a digest twice.

## Digest: build and cleaning (`core/digest/build.py`)
- `build_digest` (worker and `POST /digests/build` in `web/routes/digests.py`): model call first, then `clean_stories`, `add_sources`, digest `flush`, `save_stories`, and `digest_id` on the posts sent — only on success; a failed build marks nothing. Only `flush`, the caller commits.
- `_ask_model` is shared by build and trial: up to `MAX_ATTEMPTS` (2) calls on bad JSON (`LLMBadResponse`) or schema (`DigestSchemaError`), then `DigestFailed`; other gateway errors (`BudgetExceeded`, `PeakHoursDeferred`, `LLMAuthError`) propagate without retry.
- Priority `daily`, `purpose` `digest` or `digest_trial`.
- `digest_lock(session)`: `pg_try_advisory_lock(DIGEST_LOCK_KEY)` on a separate connection (`bind.connect()` for an `Engine`; a `Connection` in tests is used as is); yields `True`/`False`; `finally` unlocks (only if taken) and closes its own connection.
- The lock keeps the worker and the `Построить сейчас` button from building at once (double paid call, duplicate digest).
  It covers `build_digest` and the caller's `session.commit()` (`digest_step`, `digests_build`): otherwise a second builder sees the posts without `digest_id` and calls the LLM again.
- Lock busy: `digest_step` → `0` with `log.info`; `digests_build` → rollback and 400 `Сводка уже собирается — обновите страницу через минуту`. The only advisory lock in the project (a built-in DB tool, not a scheduler: root Hard rules 8).
- `clean_stories`: drops `post_ids` not in the input or of a channel other than the position's (`log.warning`), channels not in the input, empty positions and stories. Sort: more channels, then fresher, then `key`.
- An invalid key (`STORY_KEY_RE` = `^[a-z0-9][a-z0-9-]{0,62}$`) → `story-<N>` (N = story number in the answer), a repeat → `<key>-2`, `<key>-3`; a replacement never takes another story's key; `continues` is untouched.
- Route `{story_key:path}` accepts any key of old digests.
- Story (`Story`): `key`, `title`, `what_happened`, `positions` (`channel_id`, `post_ids`, `text`), `disagreement`, `new_vs_previous`, `continues`, `cross_side` (`digest_v4`: a fact channels of different sides agree on, or `null`). Old digests lack newer fields.
- The digest page shows `cross_side` as the `Сходятся стороны` block with the link `Сюжет целиком` to `/stories/{story_id}`.
- The digest page (`digest.html`) reads these fields, never computes them: `Первым написал` (`story.first`, by `first_post_id`), `Переслали` (`story.echo`), `Ждут следующей сводки: N` (`content["left_posts"]`, N > 0).
  A key missing in an old digest or an empty value → no block. The feed (`_posts.html`) shows badges `удалён` (`deleted_at`) and `изменён` (`text_changed_at`).
- `add_sources(session, stories)` after `clean_stories` in build and trial: returns new story dicts (input unchanged, same order) with `first_post_id` (earliest by `posts.date`, tie → smaller id; `None` without posts) and `echo`.
- `echo` = `[{"channel_id", "post_id"}]`: reposts (`origin_post_id` among the story's posts) in channels other than the original's, one per channel (the earliest), ordered by `(date, id)`.
- `add_sources` makes two batch reads for all stories, no writes. Computed at build time: a repost collected later is not in it; old digests lack both fields.
- A digest whose stories were all dropped is saved and marks its posts: otherwise the same posts go to the model every tick.
- `trial_digest` (prompt trial, `web/routes/prompts.py`) saves nothing (`stories`, `story_posts` included; only the gateway writes `llm_usage`), takes no lock, and takes the posts of the latest digest via `collect_input(..., digest=last)`.

## Digest: persistent stories (`core/digest/stories.py`)
- Tables `stories`, `story_posts`. `save_stories(session, digest, stories, now)` runs in `build_digest` after `add_sources` and the digest `flush` (needs `digest.id`); only `flush`.
- Key of an active story (`last_seen_at` within `STORY_ACTIVE_DAYS`, 14) → the same story (`title`, `last_seen_at = now`); a new key → a new story; key of an inactive story → `free_key` over all `stories` keys and answer keys, and a new story (it gets the new `key` in `content` too).
- Position posts go to `story_posts` (`ON CONFLICT DO NOTHING`, `uq_story_posts_story_post`: no duplicates on repeat). Each story in `content` gets `story_id`; `digest.content` is reassigned whole (root Cross-cutting invariants 3). Old digests lack `story_id`.
- `previous_stories` (input for `continues`) are not the previous digest's stories but active stories: up to `PREVIOUS_STORIES_MAX` (40) freshest by `last_seen_at`, `[{key, title}]`.
- Trial (`digest=`) takes them as of `digest.created_at` (`last_seen_at < digest.created_at`, the window counted from it too); stories updated later are not seen.
- Pages (read-only, `web/routes/stories.py`): `story_list(session, now, page)` — active stories of the page and the total, `STORIES_PAGE_SIZE` (50); a row has `posts`, `channels`, `sides` by `side_code` (`None` = `не задана`, `NO_SIDE_LABEL`).
- `story_detail(session, story_id, page)` — the story and its feed by digest, newest first, `FEED_PAGE_SIZE` (50) digests per page; `None` for an unknown id.
- `thesis_matrix(session, story_id)` — theses and side groups with channel rows; per channel and thesis the position (`support`/`oppose`) with the latest `digest_id`, then `id`, wins; no record → `None`; the side without a code is last.

## Digest: theses (`core/digest/theses.py`)
- `theses_step(session, llm, now)`: step `theses` after `digest` (`LLM_STEPS`), `purpose=theses`, priority `daily`. First action: `get_setting(session, "theses_enabled", False) is True`, else `0` without reads or calls.
- Takes only the newest digest with `created_at` within `THESES_MAX_AGE` (48 h), `theses_at IS NULL` and `theses_attempts < MAX_RUNS` (2). One call per digest.
- Input (`build_theses_input`): up to `THESES_MAX_STORIES` (10) stories with `story_id` of an existing row, ≥ `THESES_MIN_CHANNELS` (2) channels in positions and claims (`quote_ok is True`, current extractions of position posts, channels not idle: `CHANNEL_IDLE_STATUSES`) of ≥ 2 channels.
- Per story up to `THESES_MAX_CLAIMS` (40) claims and `THESES_HISTORY` (10) latest theses. `ref` = `"<post_id>:<claim_id>"`. No such stories → `theses_at = now` without a call (a story with claims of one channel only is not sent either).
- `parse_theses(data, input)`: not an object `{"stories": [...]}` → `ThesesSchemaError`. A foreign or repeated `story_id` drops the story; a `thesis_id` not among this story's theses → a new thesis, a repeated `thesis_id` → dropped.
- A `ref` not among the story's claims → dropped; a `ref` in both `support` and `oppose` → removed from both; a thesis with refs of fewer than 2 channels, empty `text` or beyond `THESES_PER_STORY_MAX` (5) → dropped; all with `log.warning`.
- `save_theses` (only `flush`): thesis by `thesis_id`, else the story's thesis with the same text (whitespace and case ignored), else new; `thesis_claims` upsert (`stance`, `digest_id`; `uq_thesis_claims_thesis_claim`): a repeat of the same digest makes no duplicates.
- Failures: `LLMBadResponse` and `ThesesSchemaError` → up to `MAX_ATTEMPTS` (2) calls in a row; `LLMRejected` → no retry. Then `theses_attempts += 1`, `theses_error` (up to `ERROR_MAX`, 500), commit; on the `MAX_RUNS`-th run also `theses_at = now`, so the digest is never paid for again.
- `BudgetExceeded`, `PeakHoursDeferred`, `LLMAuthError`, `LLMError` propagate: nothing written, the counter unchanged. Success: `theses_at = now`, `theses_error = NULL`, commit; the step returns `1`, else `0`.
