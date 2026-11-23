# Data flow

Chain: Telegram → `posts` → extraction → metric values and forecasts → digest → drafts → publishing after approval.

| Step | Module | Run by | Tables |
|---|---|---|---|
| Queue a channel | `core/collector/channels.py` (`queue_channel`) | admin: `POST /channels`; CLI `core/collector/cli.py` | `channels` |
| Resolve a channel, history, poll new posts | `core/collector/worker_tasks.py` (`run_tick`), Telethon in `core/collector/telegram.py`, writes `core/collector/store.py` (`save_posts`) | worker collection thread, `collect_pass` | `channels`, `posts` |
| Link reposts | `core/collector/origins.py` (`link_origins`), called by `save_posts` for new and text-changed posts | collection (inside `save_posts`, same commit); migration `0020` for existing posts | `posts.origin_post_id` |
| Channel quick analysis (role, topics, purpose) | `core/profile/quick.py` (`quick_analysis_step`) | worker step `channel_quick` | `channels.quick` |
| Extraction: summary, claims, forecasts, numbers, events | `core/extraction/step.py` (`extraction_step`), `run.py` (`extract_posts`, `save_results`); repost copy without LLM — `reuse.py` | worker step `extraction` | `extractions`, `forecasts`, `prompt_snapshots`, `metric_values`, `posts.status` |
| Link forecasts to questions | `core/questions/link.py` (`forecast_link_step`), `candidates.py`, writes `store.py` | worker step `forecast_link` after `extraction`; off until `settings.forecast_link_enabled` | `questions`, `forecasts.question_id`, `forecasts.polarity`, `forecasts.link_attempts` |
| Gold set and gold run | `core/extraction/gold.py` | admin: `/gold`, `POST /posts/{post_id}/gold`; run from the prompt page | `gold_items`, `gold_runs` |
| Metric backfill | `core/metrics/runs.py` (`metric_runs_step`; run created by `create_run`) | worker step `metric_runs`; the run is an admin action | `metric_runs`, `metric_values` |
| Digest by stories | `core/digest/schedule.py` (`digest_step`), `core/digest/build.py` (`build_digest`) | worker step `digest` by slots; by hand `POST /digests/build` | `digests`, `posts.digest_id`, `stories`, `story_posts` |
| Story theses | `core/digest/theses.py` (`theses_step`) | worker step `theses` after `digest`; off until `settings.theses_enabled` | `theses`, `thesis_claims`, `digests.theses_at` |
| Stories in the admin (read-only) | `core/digest/stories.py` (`story_list`, `story_detail`, `thesis_matrix`), `web/routes/stories.py` | admin: `GET /stories`, `GET /stories/{id}` | `stories`, `story_posts`, `theses`, `thesis_claims` |
| Questions in the admin | `core/questions/stats.py`, `core/questions/store.py`, `web/routes/questions.py` | admin: `/questions` pages and author actions | `questions`, `forecasts` |
| Question outcome hint | `core/questions/hints.py` (`outcome_hint_step`) | worker step `outcome_hint` after `theses`; off until `settings.outcome_hint_enabled` | `questions.hint`, `questions.hint_at` |
| Digest notice to the author | `core/telegram_setup.py` (`notify_target`, `send_via_target`) from `digest_step` | worker step `digest` | `digests.sent_at` |
| Telegram setup, `/dev` | `web/routes/dev.py`, `core/telegram_setup.py`, `core/collector/accounts.py`, `core/bot.py` | admin: section `Разработчик` | `tg_accounts`, `tg_bots`, `tg_targets`, `settings.notify_routes` |
| Channel profile | `core/profile/profile.py` (`profile_step`) | worker step `profile` | `channels.profile` |
| Story draft | `core/drafts.py` (`create_draft`) | admin: `POST /digests/{digest_id}/stories/{story_key}/draft` | `drafts` |
| Approval and publishing | `core/drafts.py` (`approve`, `publish`), `core/bot.py` | admin: `POST /drafts/{draft_id}/approve`, `.../publish` | `drafts` |

## Rules
- All LLM calls go through `core/llm_gateway`; Telegram is read only by the collector.
- Admin exceptions, only on a button press in `/dev`: login of an account that is not the active collector; Bot API (`getMe`, `getChat` + `getChatMember`, test message); publishing an approved draft.
- Publishing only from status `approved`, by a person; the worker publishes nothing.
- A forecast without a question gets its outcome from the author in the admin (`POST /forecasts/{forecast_id}/outcome`); a forecast with a question — via the question (`POST /questions/{question_id}/outcome`). Outcomes are never set automatically.
- Step details: forecast linking (up to 2 calls of 15 forecasts per tick, `daily` stream first, then `backfill` history), hints (one question per tick, at most `settings.outcome_hints_per_day` in 24 h; the step never sets the outcome),
  theses, digests — `docs/architecture/digests.md`; tick limits — `docs/architecture/worker-tick.md`.

## Admin pages for stories and questions
- `GET /stories`: active stories, 50 per page, `last_seen_at` descending; per row posts, channels, sides by `side_code`.
- `GET /stories/{id}`: feed by digest; the matrix "channel × thesis" grouped by side: for / against / empty; per pair the position with the latest `digest_id`, then `id`, wins; a cell links to `posts.url`; unknown id → 404.
- `GET /questions`: 50 per page, filter `open`/`due`/`resolved`, sort by deadline or `самые спорные` (consensus, spread, sides by own posts). `GET /questions/{id}`: forecasts by channel and date.
- Author actions: `POST /questions/{id}/outcome`, `POST /questions/{id}/merge`, `POST /forecasts/{id}/question` and `.../unlink`, `POST /questions/{id}/hint/accept` and `/hint/reject`. Full list and errors: `docs/architecture/questions-forecasts.md`.

## Extraction details (`core/extraction/`)

Batching and step (`step.py`):
- Worker step `extraction_step(session, max_batches, llm)`, `EXTRACTION_BATCHES_PER_TICK` in `worker/main.py`. Stream `daily` (`is_backfill = false`) first, then history (`backfill`); newest posts first in both.
- Channel of a batch: `daily` — the one of the newest waiting post; history — the most recently added channel with waiting posts (`Channel.created_at DESC, Channel.id DESC`), even if older channels have newer posts, so a just added channel's history is extracted soon after its collection.
- A batch is up to `BATCH_SIZE` (8) posts of one channel and one priority; metrics are taken by the channel of the first post (`metrics_for_posts`).
- The pre-filter runs lazily while a batch is taken (`_take_batch`): a filtered post becomes `skipped` at once, no LLM call; the batch is filled with the next posts.
- Pre-filter ad rule `_AD_RE` (`IGNORECASE | MULTILINE`): the separate word `erid`, `#реклама`, «на правах рекламы», «партнёрский пост», and a line made only of «реклама» (optionally with a dot or colon).
- «реклама» inside a phrase («реклама на ТВ запрещена», «рынок рекламы упал») does not skip: such posts go to the model.
- `LLMRejected`: `split_on_reject` halves the batch down to one post; it becomes `error` with the API text in `posts.error` (cut to `ERROR_MAX_LEN`), the other parts are saved.
- `ExtractionFailed` is not split: `call` in `extraction_step` turns it into a result, and every post of the part gets `error` «Модель ответила неверно дважды». A batch with all its halves counts as one in `max_batches`.
- `error` posts never retry by themselves, only through `retry_errors` (button in `web/routes/channels.py`), which also clears `posts.error`; `save_results` clears `posts.error` for `done` and `skipped`.
- The batch cost is split evenly between posts (`ExtractionItem.cost_usd`); a paid failed call is not in it but is recorded in `llm_usage`.

Reposts (`reuse.py`, `reuse_extraction(session, post) -> Extraction | None`, only `flush`):
- `_take_batch` offers every post with `origin_post_id` to it before the pre-filter. If the root has a current extraction, the repost gets a new current extraction (the previous one is reset as in `save_results`).
- The copy: `snapshot_hash` and `model` of the original, `cost_usd = 0`, `data` = `deepcopy` of the original with the repost's `post_id`, `annotate_quotes` on the repost text (`quote_ok_share` from it too), `warnings` as in the original. No forecasts.
- `data["reused_from"] = {"post_id", "extraction_id"}` is set after validation: schema models with `extra="ignore"` would drop it silently.
- Metric values of the original (with its `extraction_id`) are copied via `save_values` only for `active_metrics_for(repost channel)` and the version equal to the metric's current version.
- The post becomes `skipped` if the original has `skip`, else `done`. Root without an extraction → `None`, normal path. A retry with a ready copy of the same extraction makes no new copy.
- Copies take no place in `BATCH_SIZE` and count among the step's posts together with pre-filtered ones.
- `_live_posts` takes only posts of channels not in `CHANNEL_IDLE_STATUSES` (`paused`, `archived`, `rejected`) and skips a repost whose root is `new` (root channel not idle): it waits for the original.

Prompt input (`build.py`):
- `user` = `USER_INSTRUCTION` + `\n\n` + `json.dumps({"posts": [{"id", "date", "text"}]}, ensure_ascii=False)`; post text is only a JSON string value, not request markup (no structure forgery). Same in `core/metrics/only.py`.
- `build_prefix(prompt_text, metrics_block, topics, schema_version)` goes as `system`, posts as `user`; DeepSeek caches by prefix, so any variable content breaks the cache and changes the hash. Schema description, topics and version: `docs/architecture/prompts.md`.
- Guard `test_schema_description_hash_unchanged` calls `schema_description(DEFAULT_TOPICS, 2)` and fails on any text edit: an intended signal that future extraction hashes change.
- The snapshot is saved in `save_results`, not in `extract_posts`: the gateway commits the session after `llm_usage`, so extraction data must not change before the LLM call.

Parsing (`schema.py`):
- `parse_batch(data, expected_ids, topic_codes, indicators=None)`: an unrequested post is ignored, a repeated `post_id` keeps the first element, a bad element is skipped.
- `clean_post` repairs and writes warnings (`data["warnings"]`). `ExtractionSchemaError` only when the answer is not `{"posts": [...]}`.
- A topic outside `topic_codes` is dropped in `clean_post` with a warning; `PostExtraction` does not check topic codes (no global `TOPICS`).
- v3 fields are optional and accepted at any prompt version: `claims[].origin` (`CLAIM_ORIGINS`: `own` | `named_source` | `anonymous_source` | `rumor` | null), `forecast.condition` (string or null), `numbers[].indicator` (code from `indicators` or null).
- An insider forecast is `kind = forecast`, `origin = anonymous_source`.
- A bad v3 value (unknown `origin`, non-string `condition`, `indicator` not in the list; with no list, any is accepted) becomes null with a warning; the element stays.
- `validate_extraction(data, post_id, topic_codes)` checks one object (hand-edited gold item): `clean_post` + `PostExtraction`, `post_id` substituted, returns `(model_dump(mode="json"), warnings)`; a bad structure → `ExtractionSchemaError` with the Russian `_format_error` text.
- A post without a valid element (`ParsedBatch.missing`) is asked once more in its own batch; still absent → `failed`, `posts.error` = `POST_NOT_RETURNED`.
- A forecast without confidence gets `FORECAST_DEFAULT_CONFIDENCE`; probability is `probability_for` by `confidence_scale` from settings (`core/forecasts.py`); `carry_outcomes` carries outcomes and question links (`question_id`, `polarity`) on re-extraction.

Quotes (`quotes.py`):
- `annotate_quotes` sets `quote_ok` on every claim, event and number (no quote → `False`). For claims and events a quote shorter than `MIN_QUOTE_LENGTH` (12) chars after `normalize` is `False` too (a short quote matches almost any text); numbers have no minimum («2,5%»).
- Match: `rapidfuzz.partial_ratio` ≥ `QUOTE_THRESHOLD` (90) on normalized text (case, ё/е, quotes, dashes, spaces). An exact normalized substring is found.
- Otherwise the fragment from `partial_ratio_alignment`, widened to whole words, must have the same negation set (`не`, `нет`, `ни`, `без`, `not`, `no`, `never`, ending `n't`; on word boundaries) and the same `numbers_in` set as the quote.
- A typo passes; a lost or added «не», «5» instead of «6» fail. Applies to `claims`, `events`, `numbers`.
- A number cut by the fragment window inside a thousands group («1 200 000») gives a false fail: accepted cost.
- Numbers: `quote_ok` = quote found AND (`value` empty or the quote has a number equal to `value`). `numbers_in(text)` takes numbers as written (comma = dot, thousands spaces removed, «млрд» not rescaled), compared with `math.isclose(rel_tol=1e-9)`.
- `quote_ok_share` = share of elements with a quote and `quote_ok = True` (a number with a quote but without its value is not counted).
- Forecasts (`_forecast_rows` in `run.py`) come only from claims `kind = forecast` with `quote_ok`; numbers and events are checked but give no forecasts. `quote_ok` is read by `core/digest/input.py` and `core/drafts.py`.

Gold set (`gold.py`):
- Pure: `score_item(expected, actual)` compares two extraction objects of one post (`actual is None` → `{"missing": True}`); `score_set(pairs)` sums up a set.
- `skip_ok` = equal `skip`; if `skip` is on either side, other scores are `None`. Claims pair one to one, best first: a pair if `fuzz.ratio` of normalized texts ≥ `GOLD_MATCH_THRESHOLD` (80) or normalized non-empty quotes are equal (counts as 100).
- `claims_precision`/`claims_recall` = pairs / answer claims / gold claims; `kind_share` = pairs with equal `kind`; `deadline_share` = pairs where both are forecasts with equal `forecast.deadline`; `forecasts_expected`/`forecasts_actual` = forecast counts.
- Numbers pair on equal `value` (`math.isclose`, `rel_tol=1e-9`) and `normalize(unit)`. `topics_jaccard` on normalized topics (both empty → 1.0). Empty denominator → `None`.
- `score_set`: means over posts where the score is not `None`, sums of forecasts, `skip_accuracy`, `missing`.
- Store, only `flush`: `add_from_extraction(session, post_id) -> (GoldItem, created)` copies `data` of the current extraction without `quote_ok`, `warnings`, `reused_from` (top level and items of `claims`/`events`/`numbers`), `post_id` set explicitly.
- `add_from_extraction`: no current extraction → `LookupError`; item exists → `(item, False)`, nothing changes.
- `update_item(session, item_id, raw_json, note)`: `json.loads` + `validate_extraction` (`post_id` from the item, not the text; topics from `load_topics(session)`); any error → Russian `ValueError`, item unchanged; no item → `LookupError`. Also `delete_item`.
- `run_gold(session, prompt, llm) -> GoldRun`: all `gold_items` posts, batches up to `BATCH_SIZE` of one channel through `extract_posts(..., "daily", "extraction_trial", prompt=prompt, llm=..., metrics_block="")` and `split_on_reject` (as `trial_run`). No pre-filter.
- A batch with `ExtractionFailed`, a post rejected alone and a post the model did not return (even after the retry in `extract_posts`) are `missing` in `score_set`; `ExtractionBatch.cost_usd` counts only successful batches.
- Gateway errors (`BudgetExceeded`, `PeakHoursDeferred`, `LLMError`) propagate; no `GoldRun`. `GoldRun` (`prompt_id`, `model`, `model_id`, `items`, `scores` = `score_set`, `cost_usd`) is created AFTER all LLM calls, only `flush`.
- `GoldRun` model: name and id from the last `LLMResult` (`llm` is wrapped to remember them); with no answer at all — `resolve_model` by `model_id` of the `partial` (`trial_llm`) or by route `extraction_trial`.
- Empty gold set → `ValueError("Эталон пуст")` without a call.

- Pages (`web/routes/gold.py`, the route commits): `/gold` — the gold set, 50 per page, and the latest `RUNS_LIMIT` (50) runs; `/gold/{item_id}` — JSON form (`textarea.wide`) and a note, an edit error → 400 with the entered text; `POST /gold/{item_id}/delete`.
- `POST /posts/{post_id}/gold` — the `В эталон` button in the `Извлечено` block (`_extraction.html`, which also shows a claim's `origin` and a forecast's condition); a post already in the set → `Пост уже в эталоне`, data unchanged.
- Gold run from the `extraction` prompt version page: `gold_run` in `web/routes/prompts.py`, partial `_prompt_gold.html`, error answer `_prompt_gold_result.html`; success → `HX-Redirect: /gold` (303 without HTMX).
  The price `estimate_cost(extraction_trial, gold posts)` is on a `.paid` button with `hx-confirm`; an empty set → a hint instead of the form. Failures (rollback, 400, no `gold_runs` row) — `docs/architecture/llm-gateway.md`.
