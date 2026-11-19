# worker — worker loop, one tick per minute

Order, limits, error reactions: `docs/architecture/worker-tick.md`.

## Invariants
- `tick()` never raises: collection, LLM steps, status, alerts, ping — each in its own `try`.
- Order: `run_tick` → `run_llm_steps` → `record_status` → `_send_alerts` → `ping_healthcheck`; the last two read the status just written.
- Each step of `LLM_STEPS`: own session and `try`. `LLMAuthError` skips the rest; a model not ready → step skipped before the call (`STEP_ROUTES`), warned once per process.
- `touch_heartbeat` after collection, each step (failed too), `record_status`: container healthcheck.
- `configure_logging`: `httpx`/`httpcore` at WARNING (INFO lines hold the bot token). `HEALTHCHECK_URL` is secret: log only the class name.
- `SessionLocal` is imported inside `tick`/`main`: tests pass their own session factory.

## Traps
- New LLM step: more than a line in `LLM_STEPS` — `docs/RECIPES.md` 4.
- `python -m worker.main --once` hits Telegram and paid LLM: only on the author's request.
- Code is baked into the image: rebuild after edits (root Commands).

## Tests
`tests/CLAUDE.md` table, `worker/` row; `run_llm_steps` — `test_extraction_step.py`.
