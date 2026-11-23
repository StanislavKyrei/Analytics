# Channel quick analysis and profile

Details of `core/profile/`; the folder `CLAUDE.md` keeps only the rules for editing code.
Reactions of these steps to the other gateway exceptions: `docs/architecture/llm-gateway.md`.

## Channel quick analysis and profile (`core/profile/`)
- `quick_analysis_step` takes `review` channels with a sample in `channels.quick` but no `suggestion`, and writes `quick["suggestion"]`: role, topics, side, purpose, comment.
- The sample is `channels.quick["sample"]`, written by the collector (`core/collector/worker_tasks.py`); the posts themselves are not stored. No sample → no call, `{"no_sample": true}` is written. Both steps take up to `max_channels` (5) channels per tick.
- Roles come from `settings.roles`, match case-insensitively and are stored in canonical form; topics come from `settings.topics` via `load_topics` and are passed to `clean_suggestion` and `build_user` as a parameter, at most `MAX_TOPICS` (5).
- `LLMBadResponse`/`LLMRejected` → `suggestion = {"error", "failed_at"}`; the channel is not retried by itself, only by `Повторить анализ` (`channel_quick_retry`). Then the author picks the period (`review` → `backfill`).
- `profile_step` takes `active` channels without a profile and without `new` posts; writes `channels.profile` (`channel_stats` plus the model answer), `profile_text`, `profile_verdict`, `profile_updated_at`.
- A model error → the profile with stats and `error`, no retry; fixed by `Пересчитать` (`profile_rebuild`). The stats are written anew (`channel_stats`) with `sample_ids = []`; failed attempts cost only shows in `llm_usage`, not in `profile["cost_usd"]`.
- A channel without analysed posts gets a stats-only profile (`answer = None`) without a call and is never rebuilt by itself.
- Prompt trial: `build_profile(..., purpose="profile_trial", store=False)` from `web/routes/prompts.py`.
- `posts_per_day` spans the first to the last post, at least one day.
- Shares of ads, reposts, skipped, media-only (`media_kind` without text), edited after extraction (`text_changed_at` later than `created_at` of at least one extraction) and deleted (`deleted_at`) posts are of all channel posts, `skipped` included.
- Profiles saved before these keys lack them and `_profile.html` shows «—».
- Ads (`_ad_posts`): a `skipped` post whose pre-filter rule (`skip_reason` in `core/extraction/prefilter.py`) gives `реклама` or whose model `skip_reason` contains `реклам`.
- Metric averages: `aggregate_rows` (`core/metrics/aggregate.py`), active metrics, current version.

## Positions (`core/profile/positions.py`)
- `story_positions(session, channel_id, topic=None, page=1)` → `(list[PositionRow], total)`, `POSITIONS_PAGE_SIZE` (50); read only, no window by age.
- Stories: `story_posts` ⋈ `posts` (`channel_id`) ⋈ `digests`; freshness = the latest `digests.created_at` of the channel's links; order: freshness desc, `story_id` desc.
- `topic` (a code of `load_topics`; unknown → ignored) keeps a story if a current extraction of a channel post in it has the topic (`data["topics"]`).
- Position: in `content["stories"]` of the latest linking digest (`created_at`, then `id`) the entry with `story_id`, its position with `channel_id` → `text`, `post_ids`; none (old digests) → `text = None`, no posts.
- `posts`: `[{"post_id", "label", "url"}]` (`posts.url`, `None` without it) in one query; ids of other channels dropped.
- `PositionRow(story_id, title, text, at, posts, changes)`; `changes`: `list[StanceChange(thesis_id, thesis_text, stance, at, prev_stance, prev_at)]` from `stance_changes`.
- `stance_changes(session, channel_id, story_ids)` → `{story_id: [StanceChange]}`, one query over the channel's `thesis_claims` on the stories' theses.
- Change rule: per (thesis, digest) the larger `id` wins (as `thesis_matrix`); current = the latest digest (`created_at`, then `id`); previous = the latest earlier digest with another `stance`; none → no change.
- Dates: `digests.created_at`; changes ordered by `thesis_id`; a story without changes is absent.
- Page: tab `Позиции` (`#positions`) of `/channels/{id}`, `positions_context` in `web/routes/channels.py`, partial `web/templates/_channel_positions.html`.
- The full page shows page 1 without a topic (its `topic`, `page` belong to the feed); the topic select and the pager reload the block via `GET /channels/{id}/positions` (`topic`, `page`; `page=0` → 422).
- A row: story title → `/stories/{id}`, position text (`—` without one), its `local_dt`, post links (a label without `url`); per change the badge `позиция изменилась`, the thesis, the current stance and `прежде: поддерживал|возражал, <date>`.
- Hint `Тезисы выключены — включите шаг «Тезисы» в «Расходы и настройки»` while `theses_enabled` is not `true`; empty: `Канал пока не занимал позиций в сюжетах`.

## Author's view (`core/profile/view.py`)
- Rows of `channel_views` (only added: history); `kind`, `purpose` and model route `channel_view`.
- `build_view_input(session, channel, now)` → `ViewInput(data, left_posts)`; `data` = `{"channel": {title, role_main}, "period": {from, to}, "posts": [...], "previous": [...]}` (ISO dates, UTC).
- Posts: the channel's, `done`, `deleted_at IS NULL`, `origin_post_id IS NULL` (a repost of a post in the base goes with its original), current extraction not `skip`, `posts.date` in `[now - VIEW_DAYS, now]` (`VIEW_DAYS` 7).
- The `VIEW_MAX_POSTS` (80) newest, newest first: `post_id`, `date`, `summary`, `claims` (up to `VIEW_MAX_CLAIMS` (6) with `quote_ok is True` and a text: `kind`, `text`, `origin`), `"forwarded": true` with `fwd_from_chat_id`. `left_posts` = window posts beyond the limit. Empty `posts` → no call.
- `previous`: theses of the channel's latest view (`created_at`, then `id`) with `status != dropped`, `[{id: 1..n, text}]`, up to `VIEW_MAX_PREVIOUS` (10).
- `parse_view(data, view_input)` → `content`; not an object or empty `summary` → `ViewSchemaError`. `post_ids`: ints (not bool) of the input posts, no repeats; others dropped.
- Dropped with `log.warning`: a thesis with an empty `text` or a status not in `VIEW_STATUSES` (`new`, `same`, `changed`, `dropped`); not `dropped` without a valid `post_id`; not `new` without a `prev_id` of `previous` or with a repeated one; a forecast without text or valid `post_id`.
- `prev_text` comes from the input by `prev_id` (`None` for `new`). Up to `VIEW_MAX_THESES` (10) theses and `VIEW_MAX_FORECASTS` (10) forecasts; clipped: `summary` `SUMMARY_MAX` (1000), texts `TEXT_MAX` (500), `tone` `TONE_MAX` (200).
- `content` = `{summary, theses: [{text, post_ids, status, prev_text}], forecasts: [{text, post_ids}], tone, input_posts, left_posts}`.
- `build_view(session, channel, llm, now, priority)` → `ChannelView | None`: no input posts → `None`, no call. The call (`purpose` `channel_view`, `items=1`, system = active `channel_view` prompt) comes before own DB changes.
  `LLMBadResponse`/`ViewSchemaError` retried up to `MAX_ATTEMPTS` (2), then the last error propagates, nothing saved; `LLMRejected` and other gateway errors propagate at once.
  Then `save_snapshot(prompt text, prompt id)` and a new row: `snapshot_hash`, `model`, `cost_usd` (sum of paid attempts), `period_from`/`period_to` = `[now - VIEW_DAYS, now]`, `created_at = now`; `flush`, the caller commits.
- Schedule: `view_schedule(session)` reads `settings.channel_view_schedule` (`{"weekday": 1..7 ISO, "time": "HH:MM"}` in `APP_TZ`; junk → `DEFAULT_SCHEDULE`, Monday 06:00). `due_week_slot(now, schedule, tz)` (pure) → the latest weekly slot at or before `now`, UTC.
- Step `channel_view_step(session, llm, now)`: first `get_setting(session, "channel_view_enabled", False) is True`, else `0` with no other reads.
  One channel per tick, by `channels.id`: status not in `CHANNEL_IDLE_STATUSES`, no view with `created_at >= slot` (a button-built view closes the slot too),
  input posts exist (`EXISTS`, the input filter), attempts not used up. `build_view(..., "backfill")`; returns 1/0, commits.
- Attempts: `settings.channel_view_attempts` = `{"slot": ISO, "channels": {"<id>": {count, last_at, error}}}`; another slot reads as none.
  `ViewSchemaError`, `LLMBadResponse`, `LLMRejected` are recorded (`error` up to `ERROR_MAX` 500), not raised: up to `VIEW_MAX_ATTEMPTS` (2) per channel and slot,
  `VIEW_RETRY_PAUSE` (15 min) apart; a blocked channel does not stop the next one; success removes the channel's entry.
  `BudgetExceeded`, `PeakHoursDeferred`, `LLMAuthError`, `LLMError` propagate, not counted. One attempt = up to 2 paid calls (`MAX_ATTEMPTS`).
- Page: tab `Взгляд автора` (`#view`) of `/channels/{id}`, `view_context(session, channel, page)` in `web/routes/channels.py`, partial `web/templates/_channel_view.html` (`#channel-view` swaps itself).
  On top the latest view (`created_at`, then `id`): period, model, `cost_usd`, summary, theses with badges (`VIEW_STATUS_BADGES`: `новый`, `без изменений`, `изменился`, `снят`)
  and `было: <prev_text>` when it differs from the text, forecasts, tone, post links, `Не вошло постов: N` when `left_posts > 0`. Empty: `Срезов пока нет`.
- Older views below, folded, `VIEW_HISTORY_PAGE_SIZE` (20) per page via `GET /channels/{id}/view?page=` (`page=0` → 422); the latest stays on top of every page.
- Post links: `post_ids` of `content` looked up in `posts` of this channel in one query; others dropped (the answer is data).
- The step's failed attempt (`channel_view_attempts` entry of the channel: time, `error`) is shown until a view is built after it.
- Button `Обновить срез` (`.paid`, price `estimate_cost(session, "channel_view", 1)`, `hx-confirm`): `POST /channels/{id}/view/rebuild` → `build_view(..., "daily")`, commit, `Срез обновлён.`; attempts untouched.
  No input posts → 400 `За 7 дней нет разобранных постов — срез не построен.` without a call; `BudgetExceeded`, `PeakHoursDeferred`, `LLMBadResponse`/`ViewSchemaError` (after 2 calls), `LLMError`,
  no active prompt → `session.rollback()`, 400, nothing saved.

## How far to trust (`core/profile/trust.py`)
- `channel_trust(session, channel_id, now)` → `ChannelTrust`; read only, no LLM. Window: `posts.date` in `[now - TRUST_DAYS, now]` (`TRUST_DAYS` 30).
- `posts`: every post of the channel in the window, as in `channel_stats` (skipped, deleted and in-base reposts with `origin_post_id` included); `reposts` = `fwd_from_chat_id IS NOT NULL`, `repost_share` of `posts`.
- `claims`: dict items of `data["claims"]` of current extractions not `skip` of these posts; `quote_failed` = `quote_ok is not True`, `quote_failed_share` of `claims`.
- `origins`: shares per `TRUST_ORIGINS` (`CLAIM_ORIGINS` plus `None` = no or unknown origin) among `confirmed` claims (`quote_ok is True`); all keys always present, zeros without data.
- `few_data` («мало данных») = `claims < TRUST_MIN_CLAIMS` (20) or `posts < TRUST_MIN_POSTS` (10); counts are shown anyway. Rating and calibration keep `MIN_RATED` (10) and `CALIBRATION_MIN` (5) of `core/forecasts.py`.
- Channel page: aside card `Насколько верить` — `#channel-rating` (rating and calibration, `rating_context`), below it `#channel-trust` (`trust_context` in `web/routes/channels.py`, `now` = request time):
  reposts and failed quotes as `share% · count из total`, origin shares with `n = confirmed`, labels `ORIGIN_LABELS` of `web/routes/posts.py` (`None` → `не указан`).
  With `few_data`: badge `мало данных`, counts only, no shares and no origin list.
