# Поток данных

Цепочка: Telegram → `posts` → извлечение → значения метрик и прогнозы → сводка → черновики → публикация после одобрения.

| Шаг | Модуль | Кто запускает | Таблицы |
|---|---|---|---|
| Постановка канала в очередь | `core/collector/channels.py` (`queue_channel`) | админка: `POST /channels`; CLI `core/collector/cli.py` | `channels` |
| Разбор канала, история, опрос новых | `core/collector/worker_tasks.py` (`run_tick`), Telethon в `core/collector/telegram.py`, запись `core/collector/store.py` (`save_posts`) | шаг воркера (сбор), первым в `tick()` | `channels`, `posts` |
| Связывание повторов | `core/collector/origins.py` (`link_origins`), зовёт `save_posts` для новых и изменивших текст постов | шаг сбора (внутри `save_posts`, тот же коммит); миграция `0020` — для существующих постов | `posts.origin_post_id` |
| Быстрый анализ канала (роль, темы, цель) | `core/profile/quick.py` (`quick_analysis_step`) | шаг воркера `channel_quick` | `channels.quick` |
| Извлечение: итог, утверждения, прогнозы, цифры, события | `core/extraction/step.py` (`extraction_step`), `core/extraction/run.py` (`extract_posts`, `save_results`); повтор (`posts.origin_post_id` задан) получает копию извлечения оригинала без LLM — `core/extraction/reuse.py` (`reuse_extraction`) | шаг воркера `extraction` | `extractions`, `forecasts`, `prompt_snapshots`, `metric_values`, `posts.status` |
| Привязка прогнозов к вопросам | `core/questions/link.py` (`forecast_link_step`, `build_link_input`, `parse_links`, `apply_links`), кандидаты и выборка — `core/questions/candidates.py`, запись — `core/questions/store.py` | шаг воркера `forecast_link` после `extraction`; до 2 вызовов за тик по 15 прогнозов (поток `daily`, затем история `backfill`); выключен, пока автор не включил `settings.forecast_link_enabled` | `questions`, `forecasts.question_id`, `forecasts.polarity`, `forecasts.link_attempts` |
| Эталон и прогон по эталону | `core/extraction/gold.py` (`add_from_extraction`, `update_item`, `delete_item`, `score_item`, `score_set`, `run_gold`) | админка: `/gold` (список, правка JSON, удаление), `POST /posts/{post_id}/gold` — кнопка «В эталон» | `gold_items`, `gold_runs` |
| Пересчёт метрики по истории | `core/metrics/runs.py` (`metric_runs_step`; запуск — `create_run`) | шаг воркера `metric_runs`; заявка — действие в админке | `metric_runs`, `metric_values` |
| Сводка по сюжетам | `core/digest/schedule.py` (`digest_step`), `core/digest/build.py` (`build_digest`) | шаг воркера `digest` по слотам; вручную — `POST /digests/build` | `digests`, `posts.digest_id`, `stories`, `story_posts` |
| Тезисы по сюжетам | `core/digest/theses.py` (`theses_step`) | шаг воркера `theses` после `digest`; выключен, пока автор не включил `settings.theses_enabled` | `theses`, `thesis_claims`, `digests.theses_at` |
| Сюжеты в админке (чтение) | `core/digest/stories.py` (`story_list`, `story_detail`, `thesis_matrix`), `web/routes/stories.py` | админка: `GET /stories` (активные сюжеты по 50, `last_seen_at` убыв.: посты, каналы, стороны по `side_code`), `GET /stories/{id}` (лента по сводкам; матрица «канал × тезис» по сторонам: за / против / пусто, по каждой паре — последняя по `digest_id`, затем `id` позиция, ячейка ведёт на `posts.url`; неизвестный id — 404) | `stories`, `story_posts`, `theses`, `thesis_claims` |
| Вопросы в админке | `core/questions/stats.py` (`question_rows`, `question_stats`), `core/questions/store.py` (`set_question_outcome`, `link_forecast`, `unlink_forecast`, `merge_questions`), `web/routes/questions.py` | админка: `GET /questions` (вопросы по 50, фильтр `open`/`due`/`resolved`, сортировка по сроку или «самые спорные»: консенсус, разброс, стороны по собственным постам), `GET /questions/{id}` (прогнозы по каналам и дате), `POST /questions/{id}/outcome` (исход вопроса ставит автор), `POST /questions/{id}/merge`, `POST /forecasts/{id}/question` и `.../unlink`, `POST /questions/{id}/hint/accept` и `/hint/reject` (подсказка исхода: принять или отклонить) | `questions`, `forecasts` |
| Подсказка исхода вопроса | `core/questions/hints.py` (`outcome_hint_step`, `hint_evidence`, `build_hint_input`, `parse_hint`) | шаг воркера `outcome_hint` после `theses`; один вопрос за тик, не больше `settings.outcome_hints_per_day` за 24 ч; выключен, пока автор не включил `settings.outcome_hint_enabled`; исход шаг не ставит | `questions.hint`, `questions.hint_at` |
| Уведомление автору о сводке | `core/telegram_setup.py` (`notify_target`, `send_via_target`) из `digest_step` | шаг воркера `digest` | `digests.sent_at` |
| Настройка Telegram — `/dev` | `web/routes/dev.py`, `core/telegram_setup.py`, `core/collector/accounts.py`, `core/bot.py` | админка: раздел «Разработчик» (аккаунты и вход, боты, каналы публикации, чаты уведомлений, маршруты, проверки и тестовые сообщения) | `tg_accounts`, `tg_bots`, `tg_targets`, `settings.notify_routes` |
| Профиль канала | `core/profile/profile.py` (`profile_step`) | шаг воркера `profile` | `channels.profile` |
| Черновик поста по сюжету | `core/drafts.py` (`create_draft`) | админка: `POST /digests/{digest_id}/stories/{story_key}/draft` | `drafts` |
| Одобрение и публикация | `core/drafts.py` (`approve`, `publish`), `core/bot.py` | админка: `POST /drafts/{draft_id}/approve`, `.../publish` | `drafts` |

- Все вызовы LLM идут через `core/llm_gateway`; Telegram читается только коллектором. Исключения админки — только по нажатию в `/dev`: вход в аккаунт, который не активный коллектор; Bot API (`getMe`, `getChat` + `getChatMember`, тестовое сообщение); публикация одобренного черновика.
- Публикация — только из статуса `approved`, действием человека; воркер ничего не публикует.
- Исход прогноза без вопроса автор ставит в админке (`POST /forecasts/{forecast_id}/outcome`); исход прогноза с вопросом — вопросу (`POST /questions/{question_id}/outcome`), автоматически исход не ставится.

## Extraction details (`core/extraction/`)

Batching and step (`step.py`):
- Worker step `extraction_step(session, max_batches, llm)`, `EXTRACTION_BATCHES_PER_TICK` in `worker/main.py`. Stream `daily` (`is_backfill = false`) first, then history (`backfill`); newest posts first in both.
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
- Copies take no place in `BATCH_SIZE` and count among the step's posts together with pre-filtered ones. `_live_posts` skips a repost whose root is `new` (root channel not `rejected`): it waits for the original.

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

