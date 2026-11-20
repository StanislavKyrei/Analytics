# Channel and post statuses

`channels.status` (`CHANNEL_STATUSES` in `core/db/models.py`): `new`, `review`, `backfill`, `active`, `paused`, `archived`, `rejected`.
Idle statuses (`CHANNEL_IDLE_STATUSES`): `paused`, `archived`, `rejected`. Uniqueness of @username and `tg_id` treats only `rejected` as dead: an archived channel keeps its username.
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
| `backfill`/`active` → `paused` | `pause_channel` (`core/collector/channels.py`), `channel_pause` | pause from the admin |
| `paused` → `active` / `backfill` | `resume_channel`, `channel_resume` | `active` if the history is finished (`history_finished` in `core/collector/channels.py`: `last_polled_at` is set), else `backfill` |
| `review`/`backfill`/`active`/`paused` → `archived` | `archive_channel`, `channel_archive` | the author archived it; data stays, the username stays taken; `new` can't be archived |
| `archived` → `paused` / `review` | `unarchive_channel`, `channel_unarchive` | `review` if `analyze_only` (archived from `review`, no history period chosen), else `paused` |

Admin transitions only `flush` and raise `ValueError` (Russian text) on a disallowed source status; the route commits.
Routes of pause/resume/archive/unarchive (`web/routes/channels.py`): HTMX gets the list row `_channel_row.html`, a plain form a 303 to `next`; a disallowed transition → 400.

- An error in `resolve_step` / `backfill_step` / `poll_step` / `recheck_step` (network, FloodWait) doesn't change the status: the channel is retried next tick.
- Idle channels are neither resolved, backfilled, polled nor re-checked; posts of idle channels (`paused`, `archived`, `rejected`) are not extracted (`_live_posts`, `core/extraction/step.py`) and stay `new` while the channel is idle.
- Collection details (cursors, conditional `UPDATE` to `active`, re-check): `docs/architecture/telegram.md`.

## Subscription
`channels.subscription` (`CHANNEL_SUBSCRIPTIONS`): `none`, `want_join`, `joined`, `pending`, `want_leave`, `error`; desired and actual membership of the collector account.
The admin and channel transitions only set `want_join`/`want_leave`/`none` (`mark_join`, `mark_leave` in `core/collector/subscriptions.py`, no Telethon); the worker joins and leaves.
From the admin: the channel transitions above and `Повторить` (`POST /channels/{id}/subscription/retry`, `retry_subscription`, only from `error`, else 400).
Label and tone of each state: `SUBSCRIPTION_LABELS`, `SUBSCRIPTION_TONES` (`web/templating.py`); a private channel shows only `ссылка: задана` / `ссылка: не читается`, never the link.
Needed (`wants_subscription`): status not `archived`/`rejected`, and private (`username IS NULL`) or `backfill`/`active`/`paused`. A public `new`/`review` channel is read without it.

| Event | Before → after |
|---|---|
| private channel added (`queue_invite_channel`) | → `want_join` |
| `approve_review` (public) | → `want_join` (`mark_join`: `joined`/`pending` stay); a private one is unchanged |
| `archive_channel`, `reject_review` | `joined`/`pending` → `want_leave` (→ `none` if another row with the same `tg_id` holds `joined`/`pending`/`want_join`); `want_join`/`error` → `none` |
| `unarchive_channel` | → `want_join` if `wants_subscription` (public to `paused`, any private); a public one back to `review` stays as is |
| `pause_channel`, `resume_channel` | unchanged |
| `retry_subscription` (admin retry, optional new invite) | `error` → `want_join` (`want_leave` if no longer needed) |

`subscription_error` holds only the fixed `SUB_ERR_*` texts; it is cleared on every move to `want_join`/`want_leave`/`none`.

## Idle statuses
Every channel-status selection is one of two kinds. A new selection picks its kind; a new status → check both lists (`docs/RECIPES.md` 2).

Paid worker steps and collection — idle channels (`CHANNEL_IDLE_STATUSES`) are left out:
- by `Channel.status.notin_(CHANNEL_IDLE_STATUSES)`: `_live_posts` (`core/extraction/step.py`), `pending_forecasts` (`core/questions/candidates.py`),
  `applicable_channel_ids` and `_remaining_posts` (`core/metrics/runs.py`) with the recompute form `_run_channels` (`web/routes/metrics.py`),
  `collect_input` (not the trial by `digest=`) and `expired_without_digest` (`core/digest/input.py`), `_story_claims` (`core/digest/theses.py`);
- by an allow-list of live statuses: `run_tick` (`core/collector/worker_tasks.py`: resolve `new`, backfill `backfill`, poll and re-check `active`), `quick_analysis_step` (`core/profile/quick.py`, `review`), `profile_step` (`core/profile/profile.py`, `active`).

History and liveness — an archived channel stays visible:
- uniqueness of @username and `tg_id` (`status <> 'rejected'`): `uq_channels_username_live`, `queue_channel`, `_fetch_info`; `resolve_channel` (`mcp_server/queries.py`) puts `rejected` last;
- views and manual actions (`!= 'rejected'` or no filter): `forecasts_index` (`web/routes/forecasts.py`), the metric form `_render_form`,
  trial runs `_trial_channels` (`web/routes/metrics.py`, `web/routes/prompts.py`), `_profile_trial_channels` (`web/routes/prompts.py`: `active` or with a profile),
  `progress_context` (`web/routes/channels.py`: `polling` only for `new`/`backfill`/`active`), MCP, question statistics and calibration;
- `hint_evidence` (`core/questions/hints.py`, `outcome_hint_step`): posts of idle channels are evidence from history.
- `posts_new` of `worker_status` (`core/worker_status.py`) counts all `new` posts, idle channels' included.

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
- Reposts: a repost whose original is `new` (original channel not idle) is not selected and waits for the original; an original without a current extraction → the repost takes the normal path (pre-filter, LLM).
  What the copy holds (cost, hash, metric values): `docs/architecture/data-flow.md`.
- The quote is checked by code, not the model (`annotate_quotes`; thresholds and rules: `docs/architecture/data-flow.md`). A claim without `quote_ok` goes into no forecast, digest or draft.
- `posts.digest_id` marks posts used in a digest (`core/digest/build.py`); it doesn't change the status.
