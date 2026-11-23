# core/profile — channel quick analysis (on connect) and profile (active channel)

Details: `docs/architecture/channel-profile.md`.

## Entry points
`quick.py` (`quick_analysis_step`, first in `LLM_STEPS`), `profile.py` (`profile_step`; `build_profile`, also
for `profile_rebuild` and prompt trial, `store=False`), `stats.py` (`channel_stats`), `positions.py`, `trust.py`:
SQL only. `view.py`: weekly view, last.

## Invariants
- The answer is a hint: role only from `settings.roles`, topics from `load_topics`, examples from sample `post_id`s; the rest is dropped, long strings clipped.
- No data → no LLM call, yet a result is saved (`{"no_sample": True}`, stats-only profile), or the step retakes the channel every tick.
- `LLMBadResponse` after `MAX_ATTEMPTS` and `LLMRejected` → saved with `error`, redone only by button. Other gateway errors end the step; commit per channel.
- With `role_main` set, a profile answer needs a `CHANNEL_VERDICTS` verdict and text, else it is retried.
- `channel_stats`: `is_current` extractions only; JSON-safe dict (no `Decimal`, `datetime`) — it goes to `channels.profile` and the prompt.

## Traps
- A profile is built once, rebuilt only by hand; an `active` channel with `new` posts is skipped.
- Empty `quick["suggestion"]` = SQL NULL or JSON `null`; `channel_quick_retry` just clears it.
- `_clip` is duplicated in `quick.py` and `profile.py`.

## Tests
`test_profile*.py`; LLM — the `llm` fake.
