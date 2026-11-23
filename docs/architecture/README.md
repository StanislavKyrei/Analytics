# geo-analytics architecture

One place for what the code does not show in a minute: data flow, statuses and transitions, worker tick, LLM gateway, settings, migrations.
Read by topic, not all at once: the contents below, then the needed file; when to read what — root `CLAUDE.md` Map and Workflow.
Repository layout, hard rules and glossary — root `CLAUDE.md`; multi-module change checklists — `docs/RECIPES.md`; running and login — `README.md` and `docs/CHECKLIST.md`.
Function and status names come from the code; on a mismatch the code is right.

## Contents

- `docs/architecture/data-flow.md` — how posts flow from Telegram to extractions, metrics and digests; extraction details, story and question pages
- `docs/architecture/statuses.md` — channel and post statuses and their transitions
- `docs/architecture/worker-tick.md` — worker tick: step order, limits, reactions to errors
- `docs/architecture/llm-gateway.md` — LLM gateway: parameters, budget, `purpose`, reactions to exceptions
- `docs/architecture/prompts.md` — prompt versions, active version, snapshots and hashes
- `docs/architecture/metrics.md` — metrics: versions, `applies_to`, where values come from, recompute
- `docs/architecture/settings.md` — keys of the `settings` table: meaning, default, readers and writers; the `/settings` page
- `docs/architecture/digests.md` — digest schedule, input, build, persistent stories, theses
- `docs/architecture/channel-profile.md` — channel quick analysis and profile; stance in stories (positions, stance changes), weekly author's view (`channel_views`, schedule, step), how far to trust (rating, quote and origin shares, reposts)
- `docs/architecture/questions-forecasts.md` — forecasts, rating and calibration; questions: store, linking, graph, stats, outcome hints, pages
- `docs/architecture/drafts-publishing.md` — drafts, publishing, Bot API
- `docs/architecture/telegram.md` — Telegram accounts, bots, targets, notification routes, secret encryption, collector (client, FloodWait, tick, posts, origins)
- `docs/architecture/system-state.md` — `settings.worker_status` fields and the system state page
- `docs/architecture/alerts.md` — urgent notifications and anti-spam
- `docs/architecture/admin-security.md` — admin protection (listen address, `Origin` and `Host` checks) and the read-only MCP server (role `mcp_reader`, tools)
- `docs/architecture/migrations.md` — Alembic migration chain and table of the 3 latest, idempotency indexes, foreign keys and checks
