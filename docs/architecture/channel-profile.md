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
