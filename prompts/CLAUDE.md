# prompts — seed texts of LLM prompts (Russian)

Versions, snapshots, hash, request/answer format and every file by kind: `docs/architecture/prompts.md`. Here — rules for editing the files.
Read only the highest version of a kind (`<kind>_v<N>.md`, largest N) unless the task names another.

## Entry points
`<kind>_v<N>.md` (name checked by `_FILE_RE`, kinds — `PROMPT_KINDS`), loaded by `sync_prompt_files` (`core/prompts.py`) on start; the LLM gets `active_prompt(session, kind)` from the DB, not the file. `README.md` is for humans, never loaded.

## Invariants
- Files are seed texts only: a version already in the DB is never overwritten. Never edit or delete an existing file; a new wording = new file `<kind>_v<N+1>.md` (or a version on `/prompts`).
- A new file of a kind that has an active version stays inactive until `activate` on `/prompts`.
- Every prompt contains the word "JSON" (JSON mode, `core/llm_gateway/CLAUDE.md`, Traps); the gateway does not check it. `grep -c JSON prompts/<kind>_v<N>.md` ≠ 0.
- No placeholders: the text goes as `system` as is; braces are only JSON examples.
- Request and answer keys described in a prompt are parsed by code: change the format only together with the code (and vice versa), otherwise answers are rejected.
- New versions describe the request format explicitly, as `extraction_v2` and `metric_only_v2` do.

## Traps
- `extraction` and `metric_only` text is part of the hashed, cached prefix: any edit changes the snapshot hash; do not inflate examples.
- Answer examples parsed by tests stay one line (`## Пример`, `Пример (формат`).

## Tests
`tests/test_prompts.py` (real files, examples), `tests/test_metric_only.py`, `tests/test_drafts.py`. New file: rebuild, then `/prompts` — the version is inactive; trial run is paid.
