# core — shared package: top-level modules and package-wide rules

Subfolders have their own `CLAUDE.md`. Tests: `tests/test_<module>.py`.

## Entry points
| Modules | Topic in `docs/architecture/` |
|---|---|
| `secrets_box.py`, `secrets_rekey.py`, `telegram_setup.py`, `env_import.py` | `telegram.md` |
| `bot.py`, `drafts.py` | `drafts-publishing.md` |
| `forecasts.py` | `questions-forecasts.md` |
| `prompts.py`, `topics.py` | `prompts.md` |
| `worker_status.py` | `system-state.md` |
| `alerts.py` | `alerts.md` |

`config.py`: env `Settings`; empty variable = unset; secrets are `SecretStr`.

## Invariants
- `core` never imports `web`/`worker`; `mcp_server` only lazily (`worker_status._derived_values`). `env_import.py` imports `session_from_file` lazily: `web` skips Telethon.
- Own commits: `drafts.publish`, `sync_prompts_at_startup`, `import_at_startup`, `secrets_rekey.main`.
- `SetupError`, `PublishError`, `DraftStateError`, `BotError` texts go to the admin as is: Russian, no secrets.

## Traps
- `drafts.publish` commits `publishing` before the send; a stuck one → `resolve_publishing` by hand, no resend.
- `bot.py`: token is in the URL; never log the URL or `httpx` errors. `BotError` = class name + `description`.
- Forecast status is never stored: `forecast_status`.
- `alerts_state` changes only after a successful send.
- `worker_status` field `deepseek` = LLM state. New secret → `docs/RECIPES.md` 8 (`redact`).
- `secrets_rekey.py` covers only `_TARGETS`: LLM provider keys are re-entered on `/llm` after a key change.
