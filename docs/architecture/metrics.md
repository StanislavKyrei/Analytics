# Metrics and versions

A metric is a row in `metrics`, not code: `code` (unique, `CODE_RE`, immutable), `name`, `instruction`, `type` (`METRIC_TYPES`), `params`, `applies_to`, `group_name`,
`status` (`METRIC_STATUSES`: `draft` / `active` / `off`), `version`, `history`.
`create_metric` creates it (version 1, `draft` by default), `update_metric` changes it (`core/metrics/store.py`); both only `flush`.

Lengths (after `strip`): `name` ≤ `METRIC_NAME_MAX` = 200, `instruction` ≤ `METRIC_INSTRUCTION_MAX` = 4000;
longer → `ValueError` with a Russian message before any change (web: 400).
A channel purpose (the add-channel form and the channel card) ≤ `CHANNEL_PURPOSE_MAX` = 1000 (`web/routes/channels.py`, 400); `maxlength` in form fields is a convenience only.

## Versions
- Only `instruction`, `type`, `params` (`VERSIONED_FIELDS`) raise the version, and only when the value really differs.
  The previous state is appended to `metrics.history` (`version`, `instruction`, `type`, `params`, `changed_at`), `version` grows by 1.
  `history` holds previous versions only, never the current one, and is rebuilt as a new list (JSONB). History is never deleted.
- `name`, `group_name`, `applies_to` (`PLAIN_FIELDS`) and the status do not change the version. `code` cannot change.
- `params` are revalidated (`validate_params`) on any change of `type` or `params`: another type needs other `params`.
- `metric_values` are unique per (`post_id`, `metric_id`, `metric_version`): `save_values` upserts on `uq_metric_values_post_metric_version`
  under the metric's version at write time. Values of old versions stay under their number; charts and aggregates take the current version only.
- A new version does not recompute old posts by itself: a backfill run is needed.
- `save_values` drops, with a warning, unknown or inactive codes and values failing `validate_value`; the rest are saved.
- A value is never empty: `validate_value` rejects `None`, an empty string and an empty list.
  "No value" is a missing key in the model answer (`null` in `core/metrics/only.py`, not an error).

## Scope (`applies_to`)
Exactly one key: `{"all": true}`, `{"roles": [...]}` or `{"channel_ids": [...]}` (`validate_applies_to`, `APPLIES_KEYS`).
`applies` matches a role against both `role_main` and `role_extra` of the channel; an invalid `applies_to` applies nowhere (`False`, no exception).
The check runs on every batch (`active_metrics_for`, `applicable_channel_ids`):
a change of a channel role or of the scope acts from the next batch; saved values are not deleted.

## Where values come from
- Extraction: the metrics block (`## Метрики`, `metrics_block`) in the prefix for the channel's active metrics;
  values are saved with `extraction_id` (`core/extraction/run.py`).
- Backfill and trial run use the metric-only mode (`run_metric_only`, `core/metrics/only.py`): one metric, a batch of up to `METRIC_ONLY_BATCH` = 20 posts,
  active prompt `metric_only` (`active_prompt`, `core/prompts.py`). It saves nothing; an answer without a `values` object → `LLMBadResponse`.
- `only.build_user` uses the extraction post format: instruction + JSON `{"posts": [{"id", "date", "text"}]}`; the prefix and its hash do not depend on it.
  `only.build_prefix` is the metric prefix, not `core/extraction/build.py:build_prefix`.
- Trial run (`trial_run` in `web/routes/metrics.py`, purpose `metric_trial`, priority `daily`) shows a table and writes nothing.
  Backfill calls go with purpose `metric_run`, priority `backfill`.

## Backfill runs (`core/metrics/runs.py`, table `metric_runs`)
- `create_run` (admin) — only for an `active` metric; stores `metric_version`; `total` — posts without a value of this version, a snapshot at creation.
  Empty `channel_ids` ("all channels") — all channels that are not idle (`CHANNEL_IDLE_STATUSES`: `paused`, `archived`, `rejected`) where the metric applies; `since` — lower bound of the post date.
  Idle channels are skipped even when chosen, and a run skips a channel that became idle after it was created (`applicable_channel_ids`, `_remaining_posts`); the recompute form does not list them (the trial run still does).
- Statuses (`METRIC_RUN_STATUSES`): `pending` → `running` → `done` / `stopped`.
  Posts `done` with a current extraction are taken, newest first (`Post.date desc, Post.id desc`).
  The worker step is `metric_runs_step` (`metric_runs`, `worker/main.py`).
- Cursor `cursor_date` / `cursor_post_id` — the last post sent; the next batch is strictly after it, so a post goes to the model at most once per run, even without a value.
  Cursor and counters move and are committed in `on_result` / `on_reject` after each saved part: a worker restart continues from the cursor.
  A run is `done` when no posts remain after the cursor; an empty model answer does not finish it. `done` — posts sent, `values_saved` — values saved.
- `_runnable`: metric not `active` — the run is skipped and waits; metric `version` ≠ run `metric_version` — the run becomes `stopped`
  (values would land under the new version) and a new run is needed: `count_pending` and `_remaining_posts` look at values of one version.
  The run status is re-read before every batch (`session.refresh`), so a stop from the admin (`runs_stop`) acts from the next batch.
- Gateway errors: `LLMBadResponse` (no `values` object, not JSON, cut by `max_tokens`) is handled inside `call`: one immediate retry of the same batch (or part, when split).
  A second bad answer skips the batch like a rejected post — cursor forward, `done` grows, no values, `log.warning`;
  the skipped batch is not resent (those posts get no value of this metric until a new run).
  `LLMRejected` halves the batch (`split_on_reject`). Other `LLMError` end the step; the run stays `running`.
  The full table of reactions — `docs/architecture/llm-gateway.md`.

## Aggregates (`core/metrics/aggregate.py`)
Current version only, calendar months by post date in UTC.
`number` / `scale` → `avg`, `boolean` → `share` (line); `choice` → `shares`, `list` → `counts` over the `LIST_TOP` = 10 most frequent items of the whole period (bars);
`text` is not aggregated (`chartable`). Values of a wrong shape are skipped silently.
`channel_charts` takes metrics of any status (`active_metrics_for` — only `active`).
`aggregate_rows` / `aggregate_months` are also used by `mcp_server/queries.py`; `aggregate_rows` — by `core/profile/stats.py`: their keys are a shared contract.
