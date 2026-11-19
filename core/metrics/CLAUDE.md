# core/metrics — metrics as data: types, versions, backfill, chart aggregates

Model (versions, `applies_to`, value sources, runs, aggregates): `docs/architecture/metrics.md`.

## Entry points
`store.py` (metric rows, `save_values`), `types.py` (the only place for type and scope rules), `only.py` (`run_metric_only`, saves nothing), `runs.py` (`create_run`, step `metric_runs_step`), `aggregate.py` (charts).

## Invariants
- Change a metric only via `update_metric`: it versions `VERSIONED_FIELDS` into `metrics.history` and revalidates `params`; `code` never changes.
- A value is never empty (`validate_value`); "no value" = missing key.
- Broken `applies_to` → `applies` is `False`, no exception.
- `save_values` drops a bad item with a warning and saves the rest under the metric's current `version`.
- `runs.py`: a post goes to the model at most once per run; cursor and counters are committed in `on_result` / `on_reject` after each saved part.
- `aggregate_rows` / `aggregate_months` keys are shared with `mcp_server/queries.py` and `core/profile/stats.py`.

## Traps
- `LLMBadResponse` in `metric_runs_step`: one immediate retry, then the batch is skipped like a rejected post and never resent. Other `LLMError` end the step; the run stays `running`.
- `only.build_prefix` is not `core/extraction/build.py:build_prefix`.
- `done` in `metric_runs` = posts sent; saved values = `values_saved`.
- `channel_charts` takes metrics of any status, `active_metrics_for` only `active`.
- Metric version changed → the run is `stopped`; create a new one.

## Tests
`test_metric_*.py`; `tests/test_metric_runs.py` is large — `grep -n "def test_"`.

## See also
`core/llm_gateway/CLAUDE.md`, `core/extraction/CLAUDE.md` (metrics block, value saving), `core/db/CLAUDE.md` (`Metric`, `MetricValue`, `MetricRun`).
