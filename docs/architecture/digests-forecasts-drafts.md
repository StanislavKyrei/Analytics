# Digests, channel profile, forecasts, questions, drafts

Details of `core/digest/`, `core/profile/`, `core/questions/`, `core/forecasts.py`, `core/drafts.py` and `core/bot.py`; the folder `CLAUDE.md` files keep only the rules for editing code.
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
- A post waits for a digest if it is `done`, not `is_backfill`, its current extraction is not `skip`, `digest_id IS NULL`, `deleted_at IS NULL` (not deleted in Telegram), `origin_post_id IS NULL` (own posts only: a repost of a post in the base never gets `digest_id`)
  and `posts.created_at` (collection time, not `posts.date`) is within `MAX_AGE` (72 h).
- `expired_without_digest` (status field `digest_expired_7d`): posts that left the `MAX_AGE` window without a digest within `EXPIRED_WINDOW` (7 days).
- `expired_without_digest` has the same `deleted_at` and `origin_post_id` conditions: one "post waits" rule in both places. `estimate_input_posts` (digests page counter) goes through `collect_input`.
- At most `MAX_POSTS` (400) newest by `posts.date` go to the model and get `digest_id`; the rest wait for the next digest while within `MAX_AGE`. `content["left_posts"]` = posts left (missing in old digests, read as 0), `content["input_posts"]` = posts sent.
- The digest page shows `Ждут следующей сводки: N` when N > 0.
- A late-collected post goes to the nearest digest; a post older than `MAX_AGE` (also one cut by `MAX_POSTS` that consecutive digests did not pick up) never does.
- Only claims and events with `quote_ok is True` go to the model.
- A post element has `"forwarded": true` only for a forward from a channel outside the base (`fwd_from_chat_id IS NOT NULL`, `origin_post_id IS NULL`); others lack the key. `channels[id]` has `title`, `role`, `side_code`, `school` (`None` if unset).
- Trial (`digest=`) takes the posts of that digest by `digest_id`, without waiting rules, `MAX_AGE`, `deleted_at` or repost filters, so it never sees left-over posts. A post already in a digest stays there after deletion in Telegram.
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
- Input (`build_theses_input`): up to `THESES_MAX_STORIES` (10) stories with `story_id` of an existing row, ≥ `THESES_MIN_CHANNELS` (2) channels in positions and claims (`quote_ok is True`, current extractions of position posts) of ≥ 2 channels.
- Per story up to `THESES_MAX_CLAIMS` (40) claims and `THESES_HISTORY` (10) latest theses. `ref` = `"<post_id>:<claim_id>"`. No such stories → `theses_at = now` without a call (a story with claims of one channel only is not sent either).
- `parse_theses(data, input)`: not an object `{"stories": [...]}` → `ThesesSchemaError`. A foreign or repeated `story_id` drops the story; a `thesis_id` not among this story's theses → a new thesis, a repeated `thesis_id` → dropped.
- A `ref` not among the story's claims → dropped; a `ref` in both `support` and `oppose` → removed from both; a thesis with refs of fewer than 2 channels, empty `text` or beyond `THESES_PER_STORY_MAX` (5) → dropped; all with `log.warning`.
- `save_theses` (only `flush`): thesis by `thesis_id`, else the story's thesis with the same text (whitespace and case ignored), else new; `thesis_claims` upsert (`stance`, `digest_id`; `uq_thesis_claims_thesis_claim`): a repeat of the same digest makes no duplicates.
- Failures: `LLMBadResponse` and `ThesesSchemaError` → up to `MAX_ATTEMPTS` (2) calls in a row; `LLMRejected` → no retry. Then `theses_attempts += 1`, `theses_error` (up to `ERROR_MAX`, 500), commit; on the `MAX_RUNS`-th run also `theses_at = now`, so the digest is never paid for again.
- `BudgetExceeded`, `PeakHoursDeferred`, `LLMAuthError`, `LLMError` propagate: nothing written, the counter unchanged. Success: `theses_at = now`, `theses_error = NULL`, commit; the step returns `1`, else `0`.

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

## Forecasts (`core/forecasts.py`)
- Source: `_forecast_rows` in `core/extraction/run.py` — claims with `kind = forecast` only with `quote_ok`; a `skip` extraction has no forecasts.
- `probability` = `probability_for(confidence, confidence_scale)`; a level missing from the scale → `NULL`. `condition` comes from `claims[].forecast.condition`, `hedge` from `claims[].hedge`; empty or not a string → `NULL`.
- The condition is shown in the forecast row (`_forecast_row.html`, `Условие: …`); the hedge is stored, not shown.
- Saving the scale in the admin (`save_confidence`) recomputes `probability` of all forecasts (non-current extractions and resolved ones included) in one `UPDATE`: `recompute_probabilities(session, scale)`, only `flush`.
  The route commits it in the same transaction as the scale; on an input error nothing changes.
- Status is never stored: `forecast_status` derives it from `outcome` and `deadline` by `local_today`: `resolved` (has an outcome) / `unverifiable` (no deadline) / `due` (deadline passed) / `open`.
- The outcome `yes`/`no`/`void` is set by the author (`set_outcome`, `resolved_at` in UTC); `None` clears it. A forecast linked to a question gets its outcome only through the question (Questions: pages and author actions).
- Visible forecasts: of the current extraction or with an outcome. Re-extraction creates new forecasts.
- `carry_outcomes` moves the outcome, the question link (`question_id`, `polarity`) and `condition_void` to the new forecast with the same text (`fuzz.ratio` ≥ `QUOTE_THRESHOLD`, one-to-one pairs) and clears them on the old one: no duplicate outcomes or links.
  A linked forecast without an outcome passes on its question too. No twin found → the old forecast stays visible with `from_previous`.

## Forecasts: rating and calibration (`core/forecasts.py`, read-only)
- `channel_ratings`: Brier over records with outcome `yes`/`no` and a probability (`n` counts records); `void` and forecasts without a probability are not in Brier.
- A record is a forecast without a question, or all forecasts of a channel on one question: one record per (channel, question), its Brier = mean Brier of its forecasts, its probability for `hit_share` = mean `adjusted`, its outcome = the question outcome.
- Brier of an `opposite` forecast is computed from its own probability and outcome: the outcome is already inverted by `set_question_outcome`, so the adjusted probability with the question outcome gives the same number and there is no separate recompute.
- Shown from `MIN_RATED` (10) records; smoothed toward `B_mean` with weight `SMOOTHING_K` (10). `B_mean` = mean Brier over the records of all channels together (a channel with 100 records weighs 100 times one with 1), not the mean over channels.
- `hit_share` (`Доля верных`) = correct / counted among `yes`/`no`: correct is probability > 0.5 (or `NULL`) with `yes`, or < 0.5 with `no`; exactly 0.5 is not counted; nothing counted → `None` (UI «—»).
- Skill (`ChannelRating.skill`) = `1 − B / B_ref`, `B_ref = r·(1 − r)`, `r` = share of `yes` over the rated records (those in Brier) of all channels; 0 = no better than the base rate, above 0 = better.
  `None` when `n < MIN_RATED` or `B_ref = 0` (UI «—»); shown next to Brier.
- Calibration (`calibration(session, channel_id=None)`, `CalibrationRow`): visible forecasts with outcome `yes`/`no` and a `confidence_level`, each in its own frame (its probability and outcome, no collapse by question).
- One row per level, plus the `без оговорок` row last (`confidence_level = PLAIN_LEVEL` (4) and an empty or whitespace-only `hedge`; a subset of the level 4 row). A row: closed count `n`, share come true, mean probability (over forecasts with one, else `None`).
- A row is returned from `CALIBRATION_MIN` (5) closed forecasts. Shown on the `Калибровка` tab of `/forecasts` (`tab=calibration`, filter `channel_id`; table and ECharts: bars — share come true, line — mean probability, axis — level).
- Also a table in the `Рейтинг точности` block of the channel page.
- Pages: the table is `_calibration_table.html`, the chart `#calibration-chart` gets `calibration_chart` via `tojson`; the `rating` tab has the `Навык` column.
  On the channel page (`#channel-rating`) `rating_context` passes `calibration_rows` and `calibration_min`.

## Questions: store (`core/questions/store.py`)
A question (`questions`) is shared by forecasts of different channels; a forecast links to it via `forecasts.question_id` with `forecasts.polarity`.
Only `flush`, the caller commits; errors for the author are Russian `ValueError`.
- `adjusted(probability, polarity)` — the question's own probability: `p` for `same`, `1 - p` for `opposite`; `None` stays `None`.
- `outcome_for(outcome, polarity)` — forecast outcome from the question outcome and back (its own inverse): `opposite` swaps `yes` and `no`; `void` and `None` stay.
- Polarity (`forecasts.polarity`) is `same` or `opposite`, required for a linked forecast (`ck_forecasts_question_polarity`). Every question outcome written to a forecast goes through `outcome_for`; there is no direct `forecast.outcome = question.outcome`.
- `create_question(session, text, criterion=None, deadline=None)`: empty text → `ValueError`.
- `set_question_outcome(session, question, outcome, now=None)` sets the outcome of the question and all its forecasts in one transaction, with polarity; `None` clears everything.
- Forecasts with `condition_void` (the condition did not come true) are skipped and stay `void` — in `set_question_outcome`, `link_forecast` and `merge_questions` alike (shared `_push_outcome`).
- `link_forecast(session, forecast, question, polarity)`: the question has an outcome → the forecast gets it (its own outcome is overwritten: the canonical outcome is the question's).
- `link_forecast`: the question has none but the forecast has → the question inherits it (with polarity) and passes it to its other forecasts without an outcome (forecasts with their own outcome are untouched); neither has one → nothing changes.
- `link_forecast`: a merged question → `ValueError`; linking to another question simply replaces the previous link.
- `unlink_forecast(session, forecast)`: `question_id` and `polarity` = `NULL`; the forecast keeps its outcome, the question is unchanged.
- `merge_questions(session, source, target)`: forecasts (with their own polarity) and graph edges move to `target` (`graph.move_edges`); questions merged earlier into `source` are redirected to `target`; `source.merged_into_id = target.id`.
- `merge_questions` raises `ValueError` before any change on different non-empty outcomes, a merge with itself, or a merged question on either side.
- `merge_questions`: only `source` has an outcome → `target` inherits it; if `target` then has an outcome, it is written to all its forecasts, the moved ones included. A merged question never appears in lists or candidates.
- `forecasts.question_id` has no `ON DELETE`: questions are never deleted, only merged (`merged_into_id`, `SET NULL`).
- `merge_questions` reads forecasts via `session.flush()` + `select`, not ORM relations: `Question` has no `relationship`.

## Questions: candidates and linking (`core/questions/candidates.py`, `core/questions/link.py`)
Candidates (read-only):
- `question_candidates(session, text, deadline, now, exclude=())`: up to `CANDIDATE_LIMIT` (5) questions by descending `similarity(questions.text, text)`, at least `CANDIDATE_MIN_SIMILARITY` (0.15); not merged; no outcome or `resolved_at` within `CANDIDATE_RESOLVED_DAYS` (30).
- Deadline: the question's deadline is NULL or within `CANDIDATE_DEADLINE_DAYS` (45) of `deadline`; a forecast without a deadline skips this check. Ids in `exclude` are not taken.
- `pending_forecasts(session, limit, backfill)`: forecasts of the current extraction (`extractions.is_current`), `question_id IS NULL`, `link_attempts < MAX_LINK_ATTEMPTS` (2), post channel not `rejected`, `posts.is_backfill = backfill`; order `posts.date desc, forecasts.id desc`.

Step `forecast_link` (paid, `purpose=forecast_link`; in `LLM_STEPS` of `worker/main.py` after `extraction`; toggle — `STEP_TOGGLES` on `/settings`):
- `forecast_link_step(session, llm=call_llm, now=None)` returns the number of linked forecasts. First line: `get_setting(session, "forecast_link_enabled", False) is True`, else `0` without reading data or calling the LLM.
- Up to `FORECAST_LINK_CALLS_PER_TICK` (2) calls per run: first the stream (`pending_forecasts(..., backfill=False)`, `priority="daily"`), then history (`"backfill"`); a batch has one priority and up to `FORECAST_LINK_BATCH` (15) forecasts.
- A forecast already offered in this run is not taken again (otherwise both attempts would burn in one tick). `MAX_ATTEMPTS` (2) calls per batch: one retry of an unusable answer.
- The LLM is called before any DB change; `parse_links`, the write (`apply_links`, only `flush`, returns ids of linked forecasts) and `commit` come after, one commit per call.
- `build_link_input(session, forecasts, now)` (read-only): `{"forecasts": [{forecast_id, text, criterion, deadline, candidates: [{question_id, text, criterion, deadline}]}]}`, candidates from `question_candidates`.
- A forecast with a non-empty `condition` also gets `condition` and `condition_candidates` (same shape; candidates by the condition text, deadline not checked: a condition may precede the forecast deadline).
- The condition fields go in with any active prompt version; `v1` does not describe them and the model ignores them.
- Types: `ParsedLink(forecast_id, match, polarity, new, condition)`, `NewQuestion(text, criterion, deadline, relations)`, `ParsedCondition(match, new)`, `Relation(question_id, kind)`; `RELATION_KINDS = ("implies", "excludes", "refines")`. Not the expected object → `LinkSchemaError`.

Answer `{"links": [...]}` is data (`parse_links`, understands `v1` and `v2`; everything dropped → `log.warning`, the batch does not fail):
- `forecast_id` not in the batch or repeated → record dropped; `polarity` not `same`/`opposite` → dropped; empty `new.text` → record dropped.
- `match` not among the candidates of this very forecast → dropped (a valid `new` next to it is taken); both `match` and `new` → `match` wins; invalid `new.deadline` (not an ISO date) → empty deadline, the question is still created.
- Equal `new.text` (after `core.extraction.quotes.normalize`) with an equal deadline in one answer → one question; each forecast keeps its own polarity.
- `match` → `link_forecast`; `new` → `create_question` + `link_forecast`; outcomes are inherited by the `link_forecast` rules.

`forecast_link_v2` additions (`prompts/forecast_link_v2.md`, never activated by itself; same parser, `v1` answers still accepted): `condition: {"match": id | null, "new": {...} | null} | null`, and `relations` inside `new` (of the forecast and of the condition).
- `condition` of a forecast without `condition_candidates` in the input is dropped; `condition.match` not among this forecast's `condition_candidates` → dropped (a valid `condition.new` is taken).
- Neither valid `match` nor `new` → `condition` dropped; the forecast is still linked (the counter does not grow). A condition applies only to a linked forecast.
- Condition `match` = existing question; `new` = `create_question` (duplicate by `normalize` + deadline within one answer → one question, shared with forecast `new`s).
- Then `add_edge(condition question, forecast question, "condition", channel_id, post_id)` — `confirmed`, channel and post of the forecast. `add_edge` refusal (loop: condition and forecast are one question; merged question) → `log.warning`, the forecast stays linked.
- Condition polarity: there is no field (edges have none); matching a candidate only with the same polarity is ensured by the prompt, not the code; a condition of the opposite sense the model writes as a new question worded as the condition.
- `relations` element `{"question_id", "kind"}`: only candidates of this forecast (`candidates` for the forecast `new`, `condition_candidates` for the condition `new`), kind only `implies`/`excludes`/`refines` (`cause` and `condition` are author kinds, never created by the model).
- A bad `relations` element is dropped with `log.warning`, a repeat counts once; edge = `add_edge(new question, candidate, kind)`, `suggested`, directed from the new question to the candidate (`excludes` is symmetric in checks).
- After a batch with linked forecasts the step calls `cause_edges` for the posts of the whole batch (before `commit`).

Failures and the counter:
- `forecasts.link_attempts` + 1 for every forecast of a call that got no question (model skipped it, record dropped, `link_forecast` refused).
- Unusable answer twice (`LLMBadResponse`, `LinkSchemaError`) or `LLMRejected` (no retry) → + 1 for the whole batch. A forecast with `link_attempts >= MAX_LINK_ATTEMPTS` is not taken.
- `BudgetExceeded`, `PeakHoursDeferred`, `LLMAuthError`, `LLMError` are re-raised: nothing written, counters unchanged (calls finished earlier in this run are already committed).

## Questions: graph (`core/questions/graph.py`)
Only `flush`, the caller commits; errors for the author are Russian `ValueError`. `graph.py` does not import `store.py`; the other way round `store.merge_questions` calls `move_edges` — no import cycle.
- Table `question_edges` (model `QuestionEdge`), `from_id` → `to_id`: statuses `QUESTION_EDGE_STATUSES` — `suggested` (default; by the model or by hand) → `confirmed` | `rejected` (`decided_at` = decision time); kinds `QUESTION_EDGE_KINDS`.
- Kinds `condition`, `cause` (author, `AUTHOR_KINDS`: with `channel_id` and `post_id`, `confirmed` at once with `decided_at`). Kinds `implies`, `excludes`, `refines` (logical, `LOGIC_KINDS`): never a `post_id`, created `suggested`.
- Uniqueness: an author edge — (`from_id`, `to_id`, `kind`, `post_id`) with `post_id IS NOT NULL`; a logical one — (`from_id`, `to_id`, `kind`) with `post_id IS NULL`; an edge to itself is forbidden.
- `add_edge(session, from_id, to_id, kind, channel_id=None, post_id=None, now=None)`: `ON CONFLICT DO NOTHING`; returns the edge or `None` if one exists in any status (a rejected edge never comes back). Unknown kind, loop, missing or merged question → `ValueError`.
- `implies_cycle(session, from_id, to_id)`: recursive CTE (`UNION`, terminates on any graph) — is there a path over `confirmed implies` from `to_id` to `from_id`.
- `confirm_edge(session, edge, now=None)`, `reject_edge(...)` set `status` and `decided_at`; an edge that is not `suggested` → `ValueError` `Ребро уже обработано` (no second decision). Confirming an `implies` that closes a cycle → `ValueError`, the edge is unchanged.
- `neighborhood(session, question_id, depth=2)` (`NEIGHBORHOOD_DEPTH`): `Neighborhood(depths={question id: distance}, edges)`; recursive CTE both ways over edges not `rejected`; `edges` — all non-rejected edges between the found questions.
- `cause_edges(session, post_ids)`: `cause` edges from `because`. `because` is not a column: it is `claims[].because` in `extractions.data` of the post's current extraction, a list of `id`s of other claims of the same post; a forecast is tied to a claim by `forecasts.claim_local_id`.
- `cause_edges`: claim A (forecast with a question) relies on B (forecast with a question) → edge question(B) → question(A), `confirmed`, `channel_id` and `post_id` of the post. No question on either side, the same question on both, or a bad `because` element → no edge.
- `cause_edges` repeats create no duplicates and return only new edges; no LLM call.
- `move_edges(session, source_id, target_id)` (for `merge_questions`): edges of `source` (either end) move to `target`; edges between them (loops) and duplicates (same ends, kind and post) are deleted; of a duplicate the `target` edge stays with its status.

Consequences (read-only `consequences(session, question)`): `Consequence(edge, outcome, reason, question=None, forecast=None)` — either `question` gets `outcome` (`yes`/`no`) or `forecast` is voided (`outcome = "void"`, `question` empty).
- Only `confirmed` edges, only a non-merged question with outcome `yes`/`no`; `void` of a question yields nothing.
- `implies` A→B: A `yes` → B `yes`, B `no` → A `no`. `excludes` (either direction): `yes` → the other `no`.
- `condition` from a question with outcome `no` → `_voidable_forecasts`: forecasts of the edge's channel (`edge.channel_id`) on `to_id` with a non-empty `condition`, `condition_void = false`, no `yes`/`no` outcome (`void` without the flag is offered), visible (current extraction or with an outcome).
- "Do not impose": the target question has any outcome (the same — already applied, another — conflict) → no offer. Equal (target, outcome) pairs show once; opposite ones for one target — both.
- `void_offer(session, forecast)`: the offer to void the forecast by its condition if it exists now (a `condition` edge of the forecast's channel from a question with outcome `no`), else `None`.
- `apply_condition_void(session, forecast, now=None)`: `condition_void = True`, `outcome = "void"`, `resolved_at`; without a current `void_offer` → `ValueError`, nothing changes (the client is not trusted). The question outcome never touches a `condition_void` forecast.

Author consistency (`author_consistency(session, channel_id)`, read-only) — list of `Inconsistency(kind, first, second, first_p, second_p, value, limit, excess)` for the `Связность прогнозов` block on the channel page.
- Positions come from `stats.channel_positions` (shared `_positions` with `question_stats`); `stats` is imported inside the function, otherwise the cycle `stats` → `store` → `graph`.
- Only `confirmed` edges whose both ends have a channel position. `excludes`: sum of positions > `EXCLUDES_SUM_MAX` (1.2), pair A–B and B–A reported once. `implies` A→B: p(A) − p(B) > `IMPLIES_GAP` (0.2).
- Comparison is strict on values rounded to 6 digits (0.6 + 0.6 is not a finding). Sort by excess descending, then by question ids.
- No findings (also when step `forecast_link` is off and there are no questions) → `Противоречий не найдено`.

## Questions: stats (`core/questions/stats.py`, read-only)
- `question_rows(session, status, sort, page, now, page_size=QUESTIONS_PAGE_SIZE)` → `(rows, total)`, row `QuestionRow(question, status, stats)`, for `/questions`. Questions not merged and with an own visible forecast.
- `status` from `QUESTION_STATUSES` (`open`, `due`, `resolved`, by `deadline`/`outcome` as `forecast_status`) or `None`. Unknown values → `ValueError` (`check_question_status`, `check_question_sort`); the route answers 400.
- `sort` from `QUESTION_SORTS`: `deadline` (resolved — newest first, the rest by deadline, no deadline last; paging in SQL) or `disputed` (`самые спорные`: spread descending, then channel count; sorted in Python over all matching questions).
- `question_stats(session, question_ids)` → `{id: QuestionStats(channels, consensus, spread, sides)}`, one query. Only forecasts of posts with `origin_post_id IS NULL`, visible (current extraction or with an outcome), with a probability.
- A channel's position is its latest forecast by `posts.date`, then `forecasts.id` (reposts and earlier forecasts do not count); consensus = mean `adjusted`; spread = population standard deviation (0 for one position).
- `sides` = `SideStat(code, label, channels, consensus)` by `channels.side_code`, the unset side `не задана` last. No positions → `EMPTY_STATS` (`None`, 0 channels).
- `channel_positions(session, channel_id)` → `{question id: adjusted p}` by the latest forecast of one channel (same rules, shared `_positions`; merged questions excluded); used by `graph.author_consistency`.

## Questions: outcome hints (`core/questions/hints.py`)
Step `outcome_hint` (paid, `purpose=outcome_hint`, priority `daily`; in `LLM_STEPS` after `theses`; toggle — `STEP_TOGGLES` in the `Платные шаги` section of `/settings`).
- `outcome_hint_step(session, llm=call_llm, now=None)` returns `1` if a hint is saved (`unclear` without a call included), else `0`; commits. First line: `get_setting(session, "outcome_hint_enabled", False) is True`, else `0` without reading data or calling the LLM.
- Limit `outcome_hints_per_day` (`HINTS_PER_DAY_DEFAULT` = 10; not an integer, bool or negative → 10; not editable in the admin) over questions with `hint_at >= now - 24 h` (`HINT_WINDOW`).
- One question per tick: not merged, `outcome IS NULL`, `deadline < local_today(now)` (`core/forecasts.py`, `APP_TZ`), `hint_at IS NULL OR hint_at < now - 7 days` (`HINT_REPEAT_AFTER`), has forecasts; oldest deadline first.
- The step never sets the question outcome: it writes only `questions.hint` (a new object, JSONB) and `hint_at`.
- `hint_evidence(session, question)` (read-only): up to `EVIDENCE_MAX` (12) `done` posts with a current extraction without `skip`, `posts.search @@ (websearch_to_tsquery('russian', q) || websearch_to_tsquery('english', q))`.
- Query `q`: up to `QUERY_WORDS_MAX` (12) distinct words of length ≥ `WORD_MIN` (4) (letters and digits) from `text` and `criterion`, joined by `or`.
- Post date: from the earliest post with a forecast on the question to the end of day `deadline + AFTER_DEADLINE_DAYS` (14) (UTC); order `ts_rank` descending, then newer.
- To the model: `summary`, claims with `kind` not `forecast` (no `quote_ok` requirement), events and numbers only with `quote_ok is True`. Input (`build_hint_input`): `{"question": {text, criterion, deadline}, "evidence": [...]}`.
- No evidence → `hint = {"outcome": "unclear", "post_ids": [], "reason": "Нет постов по теме", "at"}` without a call, `hint_at = now`.
- Answer is data (`parse_hint`): `outcome` not in `HINT_OUTCOMES` (`yes`/`no`/`unclear`) or not an object → `HintSchemaError`, retried like `LLMBadResponse` up to `MAX_ATTEMPTS` (2) calls; `LLMRejected` — no retry.
- `post_ids` not from the evidence, not integers, repeats → dropped with `log.warning` (`yes`/`no` without a valid `post_id` is not rejected by code: the author decides); `reason` — a string up to `REASON_MAX` (1000).
- Success: `hint = {outcome, post_ids, reason, model, at}`. Failure after retries: `hint = {"error": ...}` (up to `ERROR_MAX`, 500). In both cases `hint_at = now`: next ticks do not repeat the call, a new attempt comes after 7 days.
- `BudgetExceeded`, `PeakHoursDeferred`, `LLMAuthError`, `LLMError` are re-raised: nothing written, `hint_at` stays empty.

## Questions: pages and author actions (`web/routes/questions.py`)
Nothing is set automatically: question outcomes, consequences, condition voids and edge decisions come only from the author's buttons.
- `GET /questions`: `question_rows`, `QUESTIONS_PAGE_SIZE` (50) per page, filter `status`, sort `deadline`/`disputed`; badge `есть подсказка` for a question without an outcome whose `hint` has no `error`.
- `GET /questions/{id}` (integer id): text, criterion, deadline, outcome, stats, forecasts by channel and date (revisions; probability and `adjusted`, polarity, post link). A merged question shows a link to the target and no actions.
- `POST /questions/{id}/outcome` (`yes`/`no`/`void`, `none` clears), `POST /questions/{id}/merge` (`target_id`, button with `hx-confirm`), `POST /forecasts/{id}/question` (`question_id`, `polarity`; relink), `POST /forecasts/{id}/unlink`: the route calls `store.py` and commits.
- Their errors: `ValueError` (different outcomes on merge, merged question, unknown polarity or question in the form) → `rollback` and 400, nothing changed; unknown question or forecast in the path → 404; success → 303 or `HX-Redirect` to the question page.
- `POST /forecasts/{id}/outcome` for a linked forecast → 400 `Исход ставится вопросу`; the forecast row (`_forecast_row.html`) has no outcome buttons and links `Вопрос №N` to `/questions/N`.
- The `Следствия` block of a question with outcome `yes`/`no`; applied one at a time: `POST /questions/{id}/consequence` (`target_id`, `outcome`; the offer is recomputed by `consequences`, not found → 400, else `set_question_outcome`).
- `POST /forecasts/{id}/condition-void`: `void_offer` + `apply_condition_void`, 400 without an offer; redirect to the condition question page.
- `GET /questions/edges` (`suggested` edges, 50 per page, linked from `/questions`): `POST /questions/edges/{id}/confirm` and `.../reject` (`confirm_edge`/`reject_edge`; a second decision or an `implies` cycle → 400).
- Manual edge `POST /questions/edges` (`from_id`, `to_id`, `kind` only `implies`/`excludes`/`refines`): `add_edge` and at once `confirm_edge`; an existing edge in any status, a loop, a merged question or a cycle → 400 with rollback. `condition` and `cause` are never added by hand.
- `GET /questions/{id}/graph` (read-only): `neighborhood` in an ECharts `graph` (node size — channels with a position, edge colour by kind, `suggested` dashed) plus the edge table as the no-JS version; a merged question links to the target's graph.
- The `Подсказка исхода` block (outcome, reason, post links). `POST /questions/{id}/hint/accept`: hint `yes`/`no` without `error`, question not merged and without an outcome (else 400); `set_question_outcome` with the hint outcome; the `hint` itself stays as a trace.
- `unclear` and `error` hints have no accept button. `POST /questions/{id}/hint/reject`: `hint = None`, `hint_at` stays.
- Page details: the path converter `{question_id:int}` keeps literal paths (`/questions/edges`) from being captured — register new literal `/questions/...` paths above it.
- `#outcome-hint`: `hint_state` (`web/routes/questions.py`) — `ready` (`yes`/`no`), `unclear`, `error`; `hint.post_ids` become `posts.url` links in one query (no url — a label without a link); `reason` is model data, escaped. `#consequences` holds the `Следствия` block.
- `/questions/edges` (`question_edges.html`, link `Предложенные связи`): `EDGES_PAGE_SIZE` (50), `id` descending; kinds shown as `влечёт` / `исключает` / `уточняет`; a hidden `page` field keeps the page in the redirect; an unknown edge → 404.
- Graph (`question_graph.html`, link `Граф связей`): node size — channel count from `question_stats`; no edges → `Связей нет` and one node. `nodes`, `edges` are Python structures, one `var ... = {{ ...|tojson }};` line each;
  question texts in the `formatter` go through `encodeHTML(String(p.data...))` (guard `test_question_graph_formatter_encodes_database_text`).

## Drafts (`core/drafts.py`)
- `create_draft(session, digest, story_key)` — by a button in the admin, never the worker; `purpose=draft`. Input: the story, its positions and up to `MAX_POSTS` (20) posts, quotes only with `quote_ok`.
- Answer `{"text"}` longer than `MAX_TEXT` (4000) is rejected, not cut (cutting would lose links).
- Links only from the input (`parse_text(data, allowed_urls)`): a link is `https?://…` or `t.me/…` without a scheme; trailing `.,;:!?)»"'` is cut, `t.me/…` compares as `https://t.me/…`.
  Any link not in the input `posts[].url` → `ValueError` `В тексте ссылка не из постов сюжета: …`.
- The check lives in `generate_draft_text`, so it holds for the prompt trial too. `MAX_ATTEMPTS` (2) calls, then `DraftFailed`.
- Statuses `DRAFT_STATUSES`: `draft` → `approved` → `publishing` → `published`. `update_text` on `approved` returns it to `draft` (approve again); on `publishing` and `published` → `DraftStateError`. `approve` — only from `draft` with non-empty text.

## Publishing (`core/drafts.py`, `web/routes/drafts.py`)
- `publish(session, draft, target, send=send_message)`: only from `approved`, only by `POST /drafts/{draft_id}/publish`; the worker and digests never publish. The row is locked `FOR UPDATE` and re-read: a double click never sends twice.
- Sending goes through `send_via_target`: the target is a `tg_targets` row (`kind=publish`), the token is its bot's, decrypted at send time.
- The draft page has `<select name="target_id">` from `publish_targets` (the default selected); the route takes `target_id` (missing → `default_publish_target`; not found or `kind` not `publish` → 400). No publish channel at all → no button.
- The feed and a published draft page show the channel label (`target_id` NULL → `канал удалён`).
- No target → `PublishError` `Не задан канал публикации — добавьте его в разделе «Разработчик»`; `BotError` (an unreadable token too) → `PublishError`, the status goes back to `approved`.
- Commit order (against double sending): after checks and target choice `publishing` is written and committed before the send — the only commit inside `core/drafts.py`; the caller commits the rest.
- Success → `published`, `published_msg_id`, `target_id` (`drafts.target_id`, `ON DELETE SET NULL`); `flush`, the route commits. `BotError` → `approved` (committed) and `PublishError`.
- A crash after the send or a failed final commit leaves `publishing`: a repeat `publish` raises `DraftStateError` `Публикация уже идёт или прервалась — проверьте канал` and sends nothing; `update_text` is refused too.
- A `publishing` draft page shows the banner `Статус публикации неизвестен: проверьте канал` and two buttons with `hx-confirm`: `POST /drafts/{id}/mark-published` (→ `published`, `published_msg_id` empty: the message is unknown) and `POST /drafts/{id}/back-to-approved` (→ `approved`).
- Both call `resolve_publishing(session, draft, published)`, only from `publishing` (else 400), and send nothing. The `Редакция` sidebar counter (`nav_counts`) counts `draft`, `approved` and `publishing`.

## Bot API (`core/bot.py`)
- Plain `httpx`, no bot libraries. `_call(method, token, payload, client=None)` returns the `result` object; any error → `BotError`.
- The token is in the URL: neither the URL nor the `httpx` exception text is logged or put into `BotError` (only the class name and Telegram's `description`, the token in it replaced with `***`).
- `httpx` INFO lines carry the full URL, so loggers `httpx` and `httpcore` are WARNING in the worker (`worker.main.configure_logging`) and MCP (`mcp_server.server.setup_logging`).
- `send_message(chat_id, text, *, token, client=None)` cuts the text to `MAX_TEXT_LENGTH` (4096); `token` is required, there is no fallback token from the environment. Also `get_me`, `get_chat`, `get_chat_member`.
- `check_publish_target(token, chat_id, *, api=None)`: `getMe` → `getChat` → `getChatMember` of the bot; returns a summary string and never raises `BotError`.
  `creator` or `administrator` (in channels with `can_post_messages`; groups lack the field, admin is enough) → `ок: …`; otherwise the reason (chat not found, bot not admin, no post right, not a member).
- Tests replace `send` or the transport with `httpx.MockTransport`.
