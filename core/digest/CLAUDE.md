# core/digest — digest by stories: schedule, selection, build, answer cleaning, theses

Details: `docs/architecture/digests.md`.

## Entry points
- `schedule.py`: step `digest_step`, pure `due_slot`, `last_digest_error`. `input.py`: `collect_input`, `expired_without_digest`.
- `build.py`: `build_digest` (worker and `POST /digests/build`), `trial_digest`, `digest_lock`, `clean_stories`, `add_sources`.
- `stories.py`: `save_stories`, `previous_stories`; read-only pages. `theses.py`: paid step `theses_step` (after `digest`).

## Invariants
1. Post → digest only via `posts.digest_id`: set after the digest is saved, on success, for posts sent to the model only; never by period.
2. `build_digest`, `save_stories`, `save_theses` only `flush`; the caller commits.
3. `digest_lock` covers `build_digest` **and** the caller's commit, else a second builder pays again. Busy: step → `0`, route → rollback + 400 `Сводка уже собирается — обновите страницу через минуту`. `trial_digest` takes no lock, saves nothing.
4. `clean_stories` keeps a post only if it is in the input and of the position's channel; `parse_theses` checks `story_id`, `thesis_id`, `ref` against the input.
5. A digest with all stories dropped is still saved and marks its posts.
6. No re-paying: `settings.digest_attempts` per slot; `digests.theses_attempts` < `MAX_RUNS`. `BudgetExceeded`, `PeakHoursDeferred`, `LLMAuthError`, `LLMError` re-raised, not counted.
7. `theses_step` first checks `get_setting(session, "theses_enabled", False) is True`; else `0`, no reads, no LLM.

## Traps
- `deleted_at IS NULL`, `origin_post_id IS NULL`, `Channel.status.notin_(CHANNEL_IDLE_STATUSES)` are in both `collect_input` and `expired_without_digest`. Trial (`digest=`) takes posts by `digest_id` without them.
- `_story_claims` (theses) skips idle channels too.
- Any digest at or after a slot closes it; a manual build neither notifies nor counts attempts.
- `MAX_AGE` counts from `posts.created_at`, not `posts.date`.

## Tests
`tests/test_digest_*.py`. Fake `llm` and `send(chat_id, text, *, token)`; a notification needs a bot, a `notify` target and the `digest` route (fixture `routed`).

## See also
`core/telegram_setup.py` (`notify_target`, `send_via_target`), `core/drafts.py` (uses digest stories).
