# Urgent notifications

`core/alerts.py`: `evaluate(session, status, now)` computes the events (from the status, `llm_usage` and `channels`); `check_and_send(session, status, *, send, now)` compares them with `settings.alerts_state` and sends messages.
The caller commits (the worker, `worker/main.py`).

## Events

| Event | Bad when | `sig` / texts |
|---|---|---|
| `telegram` | code `no_account` / `not_authorized` / `secret_unreadable` | link to `/dev` |
| `deepseek` | code `rejected` (`no_key` is not an event) | `Ключ LLM не принят: извлечение и сводки остановлены.`, link `/llm`; recovery `Восстановлено: ключ LLM снова принимается.` |
| `budget` | `month_spent >= monthly_limit_usd` | `Месячный бюджет LLM исчерпан…`; recovery `Восстановлено: месячный бюджет LLM больше не исчерпан.` |
| `disk` | `disk_free_pct` from the status is a number and `< DISK_FREE_MIN_PCT` (15); `None` or no field — no event | `sig = "low"`; `Мало места на диске сервера: свободно N% (M ГБ)…`, link `/settings`; has a recovery |
| `step_error` | `last_error` in the status | `sig` = step + first `STEP_SIG_TEXT_LIMIT` (100) characters of the text with each digit group replaced by `#` |
| `subscription` | channels: `subscription = 'error'`, `subscription_at <= now − SUBSCRIPTION_ALERT_AFTER` (24 h) | `sig` = sorted channel ids joined by `,`; link `/channels`; has a recovery |

`subscription`: a live `channels` query, not the status; `subscription_at IS NULL` (no call yet, e.g. `SUB_ERR_NO_INVITE`) is not counted.
The text `Подписка на каналы не удаётся больше суток: N (…)` names up to `SUBSCRIPTION_NAMES_LIMIT` (3) channels: `@username`, title or `#id`, never the invite.

`step_error` `sig`: changing ids, times and counters must not produce a new message; the message itself has the original text.

## Rules
- Anti-spam: `ok → bad` or another `sig` — a message at once; the same `bad` — a repeat no sooner than `ALERT_REPEAT` (6 h) after `sent_at`; `bad → ok` — one recovery message.
- `step_error`: one message per new `sig`, no repeats, no recovery (when the error is gone the state silently becomes `ok`).
- Returns the list of what was sent: `event` or `event:recovered`.
- Route: `notify_target(session, "urgent")`; sending: `send_via_target` (the target's bot token).
  No route, an unreadable token or `BotError` — one warning in the log per process, no exception raised, `alerts_state` unchanged: the message goes out on the next tick after the fix.
- `alerts_state` is written only after a successful send.
- `subscription`: another set of old errors (a new one, one fixed) is another `sig` — a message at once; none left — one recovery message.
- Texts: 1–3 lines in Russian, no secrets, ending with the link `ADMIN_URL` + `/dev` (telegram), `/llm` (deepseek), `/channels` (subscription) or `/settings` (the rest); no word `DeepSeek` in texts — `LLM`.
