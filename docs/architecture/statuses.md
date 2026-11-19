# Channel and post statuses

`channels.status` (`CHANNEL_STATUSES` in `core/db/models.py`): `new`, `review`, `backfill`, `active`, `paused`, `rejected`.
`posts.status` (`POST_STATUSES`): `new`, `skipped`, `done`, `error`. Both are guarded by a CHECK constraint.

## Channel transitions

| From → to | Who | When |
|---|---|---|
| — → `new` | `queue_channel` (`core/collector/channels.py`) via `channels_add` | channel added; `Быстрый анализ` sets `analyze_only=true` |
| `new` → `backfill` | `resolve_step` (`core/collector/worker_tasks.py`) | channel found in Telegram (not `analyze_only`) |
| `new` → `review` | `quick_fetch_step` (`worker_tasks.py`) | `analyze_only`: counters and a text sample collected |
| `new` → `rejected` | `_reject` in `_fetch_info` (`worker_tasks.py`) | channel not found, not a channel, or its `tg_id` already belongs to a live channel; reason in `channels.error` |
| `review` → `backfill` | `approve_review` (`core/collector/channels.py`), `channel_approve` | the author chose a period of 1/3/6/12 months |
| `review` → `rejected` | `reject_review`, `channel_reject` | the author rejected it after the quick analysis |
| `backfill` → `active` | `backfill_step` (`worker_tasks.py`) | empty batch or the oldest message is older than `backfill_since`; sets `last_polled_at` and `last_recheck_at` |
| `backfill`/`active` → `paused` | `channel_pause` (`web/routes/channels.py`) | pause from the admin |
| `paused` → `active` / `backfill` | `channel_resume` | `active` if the history is finished (`history_finished`: `last_polled_at` is set), else `backfill` |

- An error in `resolve_step` / `backfill_step` / `poll_step` / `recheck_step` (network, FloodWait) doesn't change the status: the channel is retried next tick.
- `paused` is neither polled nor backfilled, but its collected posts are still extracted; `rejected` is excluded from extraction.
- Collection details (cursors, conditional `UPDATE` to `active`, re-check): `docs/architecture/telegram.md`.

## Post transitions

| From → to | Who | When |
|---|---|---|
| — → `new` / `skipped` | `save_posts` (`core/collector/store.py`) | post with text / without text |
| `skipped` → `new` | `save_posts` (upsert) | a skipped post got text; `error` is not reset by the upsert |
| `done` → `new` | `save_posts` (`apply_text_change`, `core/collector/store.py`) | text changed (other hash of the normalized text) and similarity of old and new is below `TEXT_CHANGE_THRESHOLD` (95, `fuzz.ratio`) |
| `new` → `skipped` | `_prefilter` (`core/extraction/step.py`); `save_results` (`core/extraction/run.py`) | the pre-filter dropped the post without an LLM call; the model returned `skip: true` |
| `new`/`error` → `done` | `save_results` | extraction saved, `posts.error` cleared |
| `new` → `done` / `skipped` | `reuse_extraction` (`core/extraction/reuse.py`), called by `_take_batch` before the pre-filter | repost (`origin_post_id` set) whose original has a current extraction: a copy without LLM (`skipped` if the original has `skip`, else `done`) |
| `new` → `error` | `_mark_error` (`step.py`); `save_results` for `batch.failed` | the API rejected the post (`LLMRejected`); the model answered wrongly twice; no result for the post after the re-ask |
| `error` → `new` | `retry_errors` (`step.py`), `channel_retry_errors` | the retry button in the admin; `posts.error` cleared |

- Text change: the old text goes to `post_versions`, `posts.text_changed_at` = edit time. A small edit (similarity ≥ 95) also gets a version and `text_changed_at` but stays `done`.
- `posts.error` is set by `_mark_error` (cut to `ERROR_MAX_LEN` = 1000) and `save_results` (reason from `batch.failed`); cleared by `save_results` and `retry_errors`.
- The worker never takes an `error` post by itself until a person presses retry.
- Reposts: a repost whose original is `new` (original channel not `rejected`) is not selected and waits for the original; an original without a current extraction → the repost takes the normal path (pre-filter, LLM).
  What the copy holds (cost, hash, metric values): `docs/architecture/data-flow.md`.
- The quote is checked by code, not the model (`annotate_quotes`; thresholds and rules: `docs/architecture/data-flow.md`). A claim without `quote_ok` goes into no forecast, digest or draft.
- `posts.digest_id` marks posts used in a digest (`core/digest/build.py`); it doesn't change the status.
