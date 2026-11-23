# Settings (`settings` table)

Table `settings`: `key` → JSON `value`. Only `get_setting` / `set_setting` (`core/db/settings.py`) touch it; `set_setting` is an upsert, the caller commits.
The default lives in the reader's code: a key may be missing. Initial values come from migrations `0002`, `0004`, `0018` and `0027`; the Default column gives the code value, the migration value in brackets when it differs.

## Keys: meaning and default

| Key | Meaning | Default |
|---|---|---|
| `monthly_limit_usd` | monthly spending limit, USD | 20 |
| `reserve_usd` | reserve kept for `daily` | 8 |
| `peak_hours_utc` | UTC peak hours (obsolete) | `[[1, 4], [6, 10]]` |
| `llm_prices` | prices per 1M tokens (obsolete) | none |
| `llm_routes` | model per task (Key details) | migration 0016: `default` = seed model `deepseek-flash`, the rest `null` |
| `confidence_scale` | forecast confidence level → probability: list of `{level, hedges, probability}` | `[]` (migration: levels 0–6) |
| `digest_times` | digest slots, `HH:MM` in Asia/Tbilisi | `[]` (`["08:30", "19:00"]`) |
| `roles` | channel roles | `[]` (6 roles) |
| `schools` | channel "schools" | `[]` |
| `sides` | channel sides: codes for `channels.side_code` (free description is `channels.side`) | `[]` |
| `theses_enabled` | paid worker step `theses` is on (bool) | `False` (no migration; the author turns it on) |
| `forecast_link_enabled` | paid worker step `forecast_link` is on (bool) | `False` (same) |
| `outcome_hint_enabled` | paid worker step `outcome_hint` is on (bool) | `False` (same) |
| `channel_view_enabled` | paid worker step `channel_view` (weekly author's view) is on (bool) | `False` (same) |
| `channel_view_schedule` | weekly slot of the author's view: `{"weekday": 1..7 (ISO, 1 = Monday), "time": "HH:MM"}` in `APP_TZ` | `DEFAULT_SCHEDULE` `{"weekday": 1, "time": "06:00"}` (no migration; junk → default) |
| `outcome_hints_per_day` | questions that get an outcome hint per sliding 24 h (number ≥ 0; anything else → default) | 10 (`HINTS_PER_DAY_DEFAULT`; no migration) |
| `poll_interval_minutes` | how often an `active` channel is polled, minutes | 20 (`DEFAULT_POLL_INTERVAL_MINUTES`; also for a non-number or ≤ 0); below 5 → 5 (`MIN_POLL_INTERVAL_MINUTES`) |
| `collect_concurrency` | channels read at once in a collection pass | 3 (`DEFAULT_COLLECT_CONCURRENCY`; also for a non-integer); clamped to 1–5 (`MAX_COLLECT_CONCURRENCY`) |
| `recheck_interval_hours` | how often fresh posts of an `active` channel are re-read (re-check) | 24 (`DEFAULT_RECHECK_INTERVAL_HOURS`; also for a non-number or ≤ 0) |
| `recheck_window_days` | re-check depth: posts not older than this many days | 3 (`DEFAULT_RECHECK_WINDOW_DAYS`; also for a non-number or ≤ 0) |
| `request_pause_seconds` | pause between Telegram requests | 1.0 (`DEFAULT_REQUEST_PAUSE_SECONDS`; also for a non-number or < 0) |
| `telegram_flood_until` | no Telegram requests until this time after a long FloodWait (ISO UTC) | no key (`None`); not a string or not a date — ignored |
| `subscribe_per_tick` | channel subscription operations (join, leave, join-request check) per worker tick | 1 (`DEFAULT_SUBSCRIBE_PER_TICK`; also for a non-integer or < 0; 0 stops them) |
| `subscribe_per_hour` | channels with a subscription call (`channels.subscription_at`) in the last hour, at most | 20 (`DEFAULT_SUBSCRIBE_PER_HOUR`; same) |
| `worker_status` | state after a tick; fields: `docs/architecture/system-state.md` | none (`None`) |
| `digest_attempts` | build attempts of the current digest slot (`DIGEST_ATTEMPTS_KEY`) | none (`None`) |
| `channel_view_attempts` | failed author's view attempts of the current weekly slot: `{"slot": ISO, "channels": {"<id>": {count, last_at, error}}}` (`VIEW_ATTEMPTS_KEY`) | none (`None`) |
| `env_import` | mark of the one-time import of Telegram variables from `.env`: `{"done_at": ISO, "imported": [labels without values]}` | none (`None`) |
| `notify_routes` | notification routes `{"urgent": target id \| null, "digest": target id \| null}`; only a `kind='notify'` target | `{"urgent": null, "digest": null}` |
| `alerts_state` | urgent notification state `{event: {"state": "bad"\|"ok", "sig": str, "sent_at": ISO\|null}}` | `{}` |
| `topics` | post topics `[{"code", "title", "hint"}]`; `hint` explains the topic to the prompt | `DEFAULT_TOPICS` in `core/topics.py` (migration `0018`: the same six topics) |

## Keys: readers and writers
Writes `save_*` are `/settings` sections in `web/routes/settings.py` (Admin page below); `—` = not editable from the admin.

| Key | Reads | Writes |
|---|---|---|
| `monthly_limit_usd` | `core/llm_gateway/client.py` (budget: `docs/architecture/llm-gateway.md`), `core/alerts.py` (`budget` event), `web/routes/settings.py`, `web/templating.py` | `save_limits` |
| `reserve_usd` | `core/llm_gateway/client.py`, `web/routes/settings.py` | `save_limits` |
| `peak_hours_utc`, `llm_prices` | nobody: migration 0016 moved the values to the seed model (`llm_models.peak_hours_utc`, `llm_models.prices`, form on `/llm`); the keys stay in the DB | nobody |
| `llm_routes` | `llm_routes` (`core/llm_gateway/registry.py`, `ROUTES_KEY`) | `save_routes` (same file, page `/llm`) |
| `confidence_scale` | `save_results` (`core/extraction/run.py`), `web/routes/settings.py` | `save_confidence` |
| `digest_times` | `core/digest/schedule.py`, `web/routes/digests.py`, `web/routes/settings.py` | `save_digest_times` |
| `roles` | `update_card` (`core/collector/channels.py`), `core/profile/quick.py`, `core/profile/profile.py`, `web/routes/metrics.py`, `web/routes/channels.py`, `web/routes/settings.py` | `save_roles` |
| `schools` | `update_card`, `web/routes/channels.py`, `web/routes/settings.py` | `save_schools` |
| `sides` | `update_card` (a side not in the list → `Такой стороны нет в настройках.`), `web/routes/channels.py` (card select; empty = `не задана`), `web/routes/settings.py` | `save_sides` |
| `theses_enabled` | `theses_step` (`core/digest/theses.py`, `THESES_ENABLED_KEY`), `web/routes/settings.py` | `save_steps` |
| `forecast_link_enabled` | `forecast_link_step` (`core/questions/link.py`, `FORECAST_LINK_ENABLED_KEY`), `web/routes/settings.py` | `save_steps` |
| `outcome_hint_enabled` | `outcome_hint_step` (`core/questions/hints.py`, `OUTCOME_HINT_ENABLED_KEY`), `web/routes/settings.py` | `save_steps` |
| `outcome_hints_per_day` | `outcome_hint_step` (`HINTS_PER_DAY_KEY`; counts questions with `hint_at` in the last 24 h) | — |
| `channel_view_enabled`, `channel_view_schedule` | `channel_view_step`, `view_schedule` (`core/profile/view.py`, `VIEW_ENABLED_KEY`, `VIEW_SCHEDULE_KEY`), `web/routes/settings.py` (both) | `save_steps` (`channel_view_enabled`), `save_channel_view` (`channel_view_schedule`) |
| `poll_interval_minutes` | `poll_interval` (`core/collector/channels.py`), `web/routes/settings.py` | `save_collection` |
| `recheck_interval_hours`, `recheck_window_days` | `recheck_interval`, `recheck_window` (`core/collector/worker_tasks.py`) | — |
| `collect_concurrency` | `collect_concurrency` (`core/collector/channels.py`), `web/routes/settings.py` | `save_collection` |
| `request_pause_seconds` | `request_pause` (`core/collector/channels.py`), `web/routes/settings.py` | `save_collection` |
| `telegram_flood_until` | `flood_until` (`core/collector/worker_tasks.py`, `FLOOD_UNTIL_KEY`) | `run_tick` (same file): `now + seconds + 5 s` |
| `subscribe_per_tick`, `subscribe_per_hour` | `subscription_limits` for `due_subscription_ids` (`core/collector/subscriptions.py`, `SUBSCRIBE_PER_TICK_KEY`, `SUBSCRIBE_PER_HOUR_KEY`) | — |
| `worker_status` | `build_status` (keeps the previous `last_error`), `system_state` (`web/routes/settings.py`), `worker_banner` (`web/templating.py`) | `write_status` (`core/worker_status.py`, `SETTING_KEY`) from `record_status` (`worker/main.py`) |
| `digest_attempts` | `_slot_attempts` (`core/digest/schedule.py`) | `digest_step` writes and resets it; `docs/architecture/digests.md` |
| `channel_view_attempts` | `_slot_channels` (`core/profile/view.py`) | `channel_view_step` adds and removes channel entries; `docs/architecture/channel-profile.md` |
| `env_import` | `import_from_env` (`core/env_import.py`, at worker start), `web/routes/dev.py` | `import_from_env`; `docs/architecture/telegram.md` |
| `notify_routes` | `notify_routes`, `notify_target` (`core/telegram_setup.py`) | `set_notify_route`; `docs/architecture/telegram.md` |
| `alerts_state` | `check_and_send` (`core/alerts.py`, `ALERTS_STATE_KEY`) | `check_and_send`, only after a successful send; `docs/architecture/alerts.md` |
| `topics` | `load_topics` (`core/topics.py`, `TOPICS_KEY`) for `core/extraction/run.py`, `core/extraction/gold.py`, `core/profile/quick.py`, `web/routes/channels.py`, `web/routes/settings.py` | `save_topics` (`parse_topics`) |

## Key details
- `llm_routes`: `{"default": model id, <task>: model id | null}` over `ROUTE_KEYS` (`core/llm_gateway/registry.py`): `default`, `extraction`, `metric_run`, `digest`, `draft`, `channel_quick`, `profile`, `theses`, `forecast_link`, `outcome_hint`.
  `null` means `default`; a key missing from the stored value (`theses`, `forecast_link`, `outcome_hint` may be) reads as `null`.
- `confidence_scale`: `save_confidence` changes only the probabilities; in the same transaction `recompute_probabilities` (`core/forecasts.py`) recomputes `forecasts.probability` of all forecasts.
- Paid step flags: the step's first action is `get_setting(session, key, False) is True`; anything but `True` = off.
- `topics`: the migration `0018` codes are `sanctions_trade`, `money_markets`, `war_security`, `energy_commodities`, `politics`, `other`.
  `load_topics`: a bad value → `DEFAULT_TOPICS`, a bad row is skipped. `web/routes/channels.py` uses topics for the filter, labels and the quick-analysis advice; an unknown code is shown as the code itself.
  `parse_topics`: codes of existing topics are never changed or deleted, only `title`/`hint` are edited; a new topic is one row, code `TOPIC_CODE_RE` (`^[a-z][a-z0-9_]{1,39}$`), not taken.

## Rules
- The admin writes keys in groups: `apply` validates the input and saves everything in one transaction; invalid input changes nothing.
- New key: read only through `get_setting` with a default in code; add rows to both tables above; the initial value — by a migration.
- Known violation: `_roles` in `web/routes/channels.py` reads `roles` through the `Setting` model, bypassing `get_setting`.
- No secrets in `settings`: `SECRETS_KEY` is in the environment (`DEEPSEEK_API_KEY` is the fallback key of a `deepseek` provider without a key in the DB);
  LLM provider keys are in `llm_providers.api_key_enc`, Telegram secrets in `tg_accounts`/`tg_bots`, both encrypted (`core/secrets_box.py`, access via `core/telegram_setup.py`).

## Admin page `/settings` (`web/routes/settings.py`)
- Sections `SECTIONS`: `limits`, `digest_times`, `confidence`, `roles`, `schools`, `sides`, `topics`, `steps`, `collection`, `channel_view`; each is saved by `POST /settings/<section>` through `apply`.
- `sides` (`Стороны`) — a list of lines like `schools` (`save_sides`); the channel card has `<select name="side_code">` from it, the empty value is `не задана`, next to it the free field `side`.
- `steps` (`Платные шаги`) — rows of `STEP_TOGGLES` (`(settings key, label, purpose)`: `theses_enabled`, `forecast_link_enabled`, `outcome_hint_enabled`, `channel_view_enabled`);
  checked boxes come as the list `enabled` (`save_steps`), an unchecked key is written `False`; the row shows the step's spend this month, `spent_by_purpose` by its purpose.
- `topics` — a table; existing topics come as parallel lists `code`/`title`/`hint` (matched by code), a new one as `new_code`/`new_title`/`new_hint`.
- `collection` (`Сбор из Telegram`, `save_collection`, `parse_collection`): `poll` → `poll_interval_minutes` (integer 5–`MAX_POLL_INTERVAL_MINUTES` = 1440),
  `concurrency` → `collect_concurrency` (integer 1–`MAX_COLLECT_CONCURRENCY`), `pause` → `request_pause_seconds` (number `MIN_REQUEST_PAUSE_SECONDS` = 0.5 – `MAX_REQUEST_PAUSE_SECONDS` = 30).
  The form shows what the readers return (`poll_interval`, `collect_concurrency`, `request_pause`), so a stored out-of-range value appears as the value in effect; the readers accept wider values than the form.
- `channel_view` (`Взгляд автора: расписание`, `POST /settings/channel-view`, `save_channel_view`, `parse_channel_view`): `<select name="weekday">` of `WEEKDAYS` (1 = `Пн` … 7 = `Вс`) and `time` (`HH:MM`, normalised to two-digit hours)
  → `channel_view_schedule` `{"weekday", "time"}`; a bad day or time → 400, nothing written. The form shows `view_schedule`, so junk appears as `DEFAULT_SCHEDULE`.
- No price or peak-hour forms here (they are in the model card on `/llm`), but `web/routes/llm.py` uses `parse_prices`, `parse_peak_hours`, `PRICE_FIELDS`, `fmt_num` from this file — do not delete them.
- The recent calls table (`CALLS_LIMIT`, 50) has a model column (`llm_usage.model`).
