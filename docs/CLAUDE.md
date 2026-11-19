# docs — project documentation: layout and upkeep

## Entry points
- `docs/architecture/` topics (contents `docs/architecture/README.md`; read only needed); `docs/RECIPES.md` multi-module checklists.
- For humans: `docs/CHECKLIST.md` (author steps, keys, live checks), `docs/DEPLOY.md` (server).
- `docs/requests/<ID>.md` requests, `docs/spec/` product specs, `docs/tasks/STATUS.md` + plans in progress.

## Language
English: code, identifiers, comments, all CLAUDE.md, `.claude/*`, `docs/architecture/*`, `docs/RECIPES.md`.
Russian: UI, `prompts/*.md` (not `prompts/CLAUDE.md`), `README.md`, `docs/README.md`, `docs/CHECKLIST.md`, `docs/DEPLOY.md`, `docs/spec/`, `docs/requests/`, `docs/tasks/` plans, `docs/DB_INVENTORY.md` (dated DB snapshot), commits.
Russian strings code or tests compare: verbatim in backticks (grep `web/`, `core/`, `tests/` first).

## Invariants
- Truth: code, then topics, then the request; conflict → stop, ask the author.
- Lifecycle: request → `/task` plan in `docs/tasks/` → `/auto` → plan deleted (git), author steps → `docs/CHECKLIST.md`, `STATUS.md` row stays.
- Current state only; a removed thing only if it left a DB or env trace. Requests are snapshots, not rewritten.
- Code names in backticks as in code; paths from the root. No self-aging counts; constant values next to their name.
- Topic = overview and tables, CLAUDE.md = editing rules; no duplication.

## Guard
`tests/test_docs.py`: backtick paths exist, migration lists (`docs/RECIPES.md`), `tests/CLAUDE.md` table, contents links, a CLAUDE.md per code folder; CLAUDE.md size (each, total), line length, no Cyrillic in headings (budgets: constants there). Runs in `dev`.
