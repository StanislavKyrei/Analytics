# Forecasts and questions

Details of `core/forecasts.py` and `core/questions/`; the folder `CLAUDE.md` files keep only the rules for editing code.
Reactions of these steps to the other gateway exceptions: `docs/architecture/llm-gateway.md`.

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
- Also a table in the `Рейтинг точности` block of the channel page (inside the `Насколько верить` card, `docs/architecture/channel-profile.md`).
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
- `pending_forecasts(session, limit, backfill)`: forecasts of the current extraction (`extractions.is_current`), `question_id IS NULL`, `link_attempts < MAX_LINK_ATTEMPTS` (2), `posts.is_backfill = backfill`; order `posts.date desc, forecasts.id desc`.
  Post channel not idle (`CHANNEL_IDLE_STATUSES`: `paused`, `archived`, `rejected`): forecasts of a sleeping channel wait for it to resume.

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
