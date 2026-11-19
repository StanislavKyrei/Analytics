# core/extraction — posts: pre-filter, prompt build, LLM call, answer and quote checks, storage

Batching, reuse, parsing, quotes, gold set: `docs/architecture/data-flow.md`; prefix and snapshot: `docs/architecture/prompts.md`.

## Entry points
- `step.py`: `extraction_step` (worker): `daily` first, then `backfill`, newest first; `retry_errors` (`error` → `new`).
- `run.py`: `extract_posts` (LLM call and parse, writes nothing), `save_results` (all writes); also in `web/routes/` `posts.py`, `prompts.py`.
- `prefilter.py`, `build.py`, `schema.py`, `quotes.py`, `reuse.py` (repost copy), `gold.py` (gold set).

## Invariants
- Pipeline: `skip_reason` → `build_prefix` + `build_user` → `extract_posts` → `parse_batch` → `annotate_quotes` → `save_results`. A repost whose root has a current extraction gets `reuse_extraction` (copy, no LLM) instead.
- Every extraction stores `snapshot_hash` and `model` (root Hard rules 7); the snapshot is saved in `save_results`, after the LLM call.
- The prefix (`system`) is byte-identical for equal arguments (provider cache). Post text is only a JSON string value in `user` (`build_user`).
- Answer is data: unrequested post ids are ignored; `clean_post` repairs or drops a bad element with a warning; `ExtractionSchemaError` only for a broken structure. A missing post is asked once more, then `failed`.
- Forecasts only from claims `kind = forecast` with `quote_ok`; digests and drafts take only claims with `quote_ok is True`.
- A new extraction becomes `is_current`; the old one is reset first (`uq_extractions_current`) and kept with its forecasts.
- Metric values only for codes in the prefix (`batch.metrics`); an explicit `metrics_block` (trial) saves none.
- `LLMRejected` → `split_on_reject` down to one post, which gets `error` with the API text. Reactions: `docs/architecture/llm-gateway.md`.

## Traps
- `ExtractionFailed` does not split: the whole part gets `error`. A batch with its halves counts once in `max_batches`.
- `_AD_RE` is narrow: «реклама» inside a phrase is not skipped. `core/profile/stats.py` reuses `skip_reason`.
- `test_schema_description_hash_unchanged` fails on any schema text edit on purpose: hashes change (topic edits change them too).
- `quote_ok` is a key in `extractions.data`, not a column. A fuzzy quote also needs equal negations and `numbers_in`.
- `reused_from` is set after validation: schema models would drop it.

## Tests
`test_prefilter.py`, `test_extraction_build.py`, `test_extraction_schema.py`, `test_quotes.py`, `test_extraction_gold.py`, `test_extraction_reuse.py`, `test_extraction_step.py`, `test_extraction_run.py` (large: grep `def test_`). Fake `llm` finds post ids in `user` by `\{"id": (\d+), "date"`.

## See also
`core/prompts.py`, `core/metrics/store.py`, `core/forecasts.py` (`carry_outcomes`), `docs/architecture/statuses.md`.
