# Worker tick

Collection internals (client, FloodWait, accounts, re-check): `docs/architecture/telegram.md`. What each step does on gateway errors: `docs/architecture/llm-gateway.md`. Status fields: `docs/architecture/system-state.md`.

## Startup and loop
- Before the first tick `main()` calls `configure_logging`, `warn_if_fallback_key`, `sync_prompts_at_startup`, then `import_at_startup` (`core/env_import.py`).
- `import_at_startup` is a one-time import of the Telegram variables of `.env` into the database; a failure is logged and doesn't stop the worker; the result is one line `env import: …` (labels without values).
- `tick()` in `worker/main.py` runs every `TICK_SECONDS` = 60 s (`python -m worker.main`); `--once` — one tick and exit; `--force-poll` — see below. An exception in a tick is logged, the loop goes on.
- `force_poll`: `run_tick` polls all `active` channels without waiting for `poll_interval_hours`. In loop mode the flag applies to every tick; compose runs the worker without it.

## Order
1. Collection: `run_tick` (`core/collector/worker_tasks.py`).
   - Reads the **active account** from `tg_accounts` on every tick: an account change in the admin applies from the next tick.
   - Without connecting: no active account → `no_account`; status not `authorized` → `not_authorized`; secrets unreadable → `secret_unreadable`.
   - Rebinding (no Telegram, commit): `joined`/`pending` rows of another account (or none) that still need the subscription (`wants_subscription`) → `want_join`. Then `settings.telegram_flood_until` in the future → `flood_wait`.
   - Then the subscription loop: one `subscription_step` per channel of `due_subscription_ids` (`want_leave`, then `want_join`, then due `pending`; at most `subscribe_per_tick`, within `subscribe_per_hour`), commit per channel; `TickResult.subscribed` = operations done.
     A failure (network) → rollback, `errors`, class name only in the log. A queue emptied by the limits is no work: with nothing else → no connection.
   - Then: resolve `new` channels (`analyze_only` too); one history batch per `backfill` channel (including those just resolved); poll `active` channels whose `last_polled_at` is older than `poll_interval_hours`.
   - The read lists are taken after the subscription loop: a private `new` joined in this tick is resolved in it. A private channel is read only when `subscription = 'joined'` and `subscribed_account_id` = the active account.
   - Then re-check `active` channels with empty `last_recheck_at` or older than `recheck_interval_hours` (`recheck_step`, no LLM; `TickResult.rechecked` = posts asked).
   - Idle channels (`paused`, `archived`, `rejected`) are never read, `force_poll` included; only they left → no connection, unless their subscription is due (join a `paused`, leave an `archived`/`rejected`).
   - One channel's error is rolled back, the others go on. `ChannelAccessLost` on a read → the subscription becomes `error` `SUB_ERR_PRIVATE` (commit, counted in `errors`); a private channel is then no longer read.
   - FloodWait up to `FLOOD_WAIT_INLINE_MAX` (30 s) is waited out inside the tick; longer → `FloodWaitTooLong` aborts the tick's collection (rollback, `telegram_flood_until = now + seconds + 5 s`, code `flood_wait`).
     Following ticks skip the Telegram part until then, with no connection and no requests (root Hard rules 5). LLM steps, digest and alerts run as usual.
2. LLM steps `LLM_STEPS` in order: `channel_quick` → `extraction` → `forecast_link` → `metric_runs` → `digest` → `theses` → `outcome_hint` → `profile`, each in its own session and `try`.
   No step takes posts or channels of idle channels, except `outcome_hint` (history as evidence); the list of selections: `docs/architecture/statuses.md`, section "Idle statuses".
   Paid steps with a flag in `settings` (`forecast_link`, `theses`, `outcome_hint`) return 0 with the flag off, reading no data and calling no LLM.
3. `record_status` — writes the system state.
4. Urgent alerts: `_send_alerts(status)` — `core/alerts.check_and_send` on the status just written, own session with `commit`.
   No status (writing failed) → skipped; any exception is logged, the tick doesn't fail. Only the names of sent events are logged.
5. External monitor ping: `ping_healthcheck(settings, status)` — if `HEALTHCHECK_URL` is set, GET it; with `status is None`, `telegram != "ok"` or `deepseek != "ok"` (`flood_wait` too) — GET `<url>/fail`.
   Timeout 5 s (`HEALTHCHECK_TIMEOUT`); any exception is swallowed, only the class name is logged (the URL holds a token). Without `HEALTHCHECK_URL` no requests.

## Heartbeat and container health
- `touch_heartbeat()` updates the mtime of `HEARTBEAT_PATH` (`/tmp/heartbeat`; errors swallowed) after collection, after every LLM step (inside `run_llm_steps`, parameter `heartbeat`, also after a failed step) and after `record_status`.
- Healthcheck of the `worker` container (`docker-compose.yml`): `python -c` checks that the mtime of `/tmp/heartbeat` is under 30 min (1800 s); missing or older → `unhealthy` (`interval` 60 s, `timeout` 10 s, `retries` 3, `start_period` 120 s).
- Docker itself doesn't restart the container — cron on the server does (`docs/DEPLOY.md`).
- Logs of all services rotate with the `json-file` driver (`max-size` 10m, `max-file` 5; anchor `x-logging` in compose).

## Limits per tick
- `EXTRACTION_BATCHES_PER_TICK` = 10 extraction batches (up to `BATCH_SIZE` = 8 posts each; stream `is_backfill=false` first, then history).
- `METRIC_RUN_BATCHES_PER_TICK` = 10 metric backfill batches (for all runs together).
- `quick_analysis_step` and `profile_step` — 5 channels each (`max_channels`); `digest_step` — at most one digest; `theses_step` — one digest and one LLM call.
- `forecast_link_step` — up to `FORECAST_LINK_CALLS_PER_TICK` = 2 calls of `FORECAST_LINK_BATCH` = 15 forecasts; `outcome_hint_step` — one question (at most `outcome_hints_per_day` in a sliding 24 h).

## `run_llm_steps`
`run_llm_steps(settings, session_factory, steps=None, heartbeat=touch_heartbeat)` returns `LLMStepsResult` (`results`, `auth_failed`, `last_error`).
- Before the steps, in its own session, each step's model is checked (`registry.model_ready`). Route by `STEP_ROUTES`: `channel_quick`, `extraction`, `forecast_link`, `metric_runs` → `metric_run`, `digest`, `theses`, `outcome_hint`, `profile`; no own model — `default`.
- Model not ready (no key, model or provider disabled) → only that step is skipped, the others run; `log.warning` once per process per (step, reason) pair (`_warned`).
- The check itself failing (no database) → `log.exception`, all steps skipped. `DEEPSEEK_API_KEY` counts only as the fallback key of a `kind = deepseek` provider without a key in the database.
- `LLMAuthError` — warning, `auth_failed=True`, the remaining steps of the tick are skipped; the next tick tries again.
- `BudgetExceeded` — warning, the step waits for the next tick; other steps run. `PeakHoursDeferred` — info, the same. Neither goes into `last_error`.
- Any other exception — `log.exception`, `last_error = (step, text)`, the next steps run.

## `record_status`
At the end of the tick writes `settings.worker_status` via `build_status` / `write_status` (`core/worker_status.py`).
A write failure is logged and not raised (returns the written status or `None`). An LLM step error wins over a collection error; with no new error the previous one is kept.
