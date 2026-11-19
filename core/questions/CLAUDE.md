# core/questions — questions: canonical forecasts that channel forecasts link to

Store, linking, graph, stats, hints in detail: `docs/architecture/digests-forecasts-drafts.md` (Questions sections).

## Entry points
- `store.py`: `create_question`, `set_question_outcome`, `link_forecast`, `unlink_forecast`, `merge_questions`; polarity: `adjusted`, `outcome_for`.
- `candidates.py`: `question_candidates`, `pending_forecasts`. `stats.py`: `/questions` list, `question_stats`, `channel_positions`.
- `link.py`: paid step `forecast_link_step`: `build_link_input` → LLM → `parse_links` → `apply_links`.
- `hints.py`: paid step `outcome_hint_step`. `graph.py`: edges, consequences, condition void, `author_consistency`.
- Author actions: `web/routes/questions.py`.

## Invariants
1. A question outcome reaches a forecast only via `outcome_for` (`opposite` swaps `yes`/`no`), never `forecast.outcome = question.outcome`. A linked forecast needs a polarity; `condition_void` forecasts stay `void`.
2. Question outcomes, consequences, condition voids: only by an author button, one at a time; the server recomputes the offer (`consequences`, `void_offer`). `outcome_hint_step` writes only `questions.hint`, `hint_at`.
3. Both steps first check `get_setting(session, "forecast_link_enabled" | "outcome_hint_enabled", False) is True`; else 0, no reads, no LLM.
4. No re-paying each tick: `forecasts.link_attempts` < `MAX_LINK_ATTEMPTS`; `hint_at = now` on success and failure. `BudgetExceeded`, `PeakHoursDeferred`, `LLMAuthError`, `LLMError` are re-raised, nothing written.
5. Answers are data: ids must come from the input (own candidates, evidence posts). The model makes only `suggested` `implies`/`excludes`/`refines` edges; `condition`/`cause` are author edges.
6. Questions are never deleted, only merged; a merged one is not listed, offered or linked. Edges: `ON CONFLICT DO NOTHING`, a rejected one never returns.

## Traps
- `merge_questions` reads forecasts via `flush` + `select`: `Question` has no `relationship`.
- Import cycle: `graph.py` never imports `store.py`; `author_consistency` imports `stats` inside the function.
- `because` is `claims[].because` in `extractions.data`, not a column (`cause_edges`).
- A forecast offered once in a run is not retaken: both attempts would burn in one tick.
- A linked forecast's own outcome → 400 `Исход ставится вопросу` (`web/routes/forecasts.py`); author routes turn `ValueError` into rollback + 400.

## Tests
`tests/test_questions_*.py`: store, candidates, stats, graph, link (`FakeLLM`: queue of answers, exceptions, functions of input), hints; helpers `make_extraction`, `add_forecast` in `tests/test_forecasts.py`.

## See also
`core/forecasts.py` (`carry_outcomes` carries `question_id`, `polarity`, `condition_void`; `channel_ratings`).
