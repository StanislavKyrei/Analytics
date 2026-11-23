# worker — collection thread and LLM loop

Loops, order, limits, error reactions: `docs/architecture/worker-tick.md`.

## Invariants
- Thread `collector` loops `collect_pass`; main thread `llm_tick`, sole `worker_status` writer (via `CollectState`). Neither raises.
- `llm_tick`: `run_llm_steps` → `record_status` → `_send_alerts` → `ping_healthcheck`; the last two read the new status.
- Each step of `LLM_STEPS`: own session and `try`. `LLMAuthError` skips the rest; a model not ready → step skipped before the call (`STEP_ROUTES`), warned once per process.
- Healthcheck files: `HEARTBEAT_PATH` (LLM), `COLLECT_HEARTBEAT_PATH`.
- `configure_logging`: `httpx`/`httpcore` at WARNING (INFO lines hold the bot token). `HEALTHCHECK_URL` is secret: log only the class name.
- Loops take session factory, `stop`, heartbeat as parameters (tests).

## Traps
- New LLM step: more than a line in `LLM_STEPS` — `docs/RECIPES.md` 4.
- `python -m worker.main --once` hits Telegram and paid LLM: only on the author's request.
- Code is baked into the image: rebuild after edits (root Commands).

## Tests
`tests/CLAUDE.md` table, `worker/` row; `run_llm_steps` — `test_extraction_step.py`.
