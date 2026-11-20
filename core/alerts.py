"""Urgent alerts: which events are bad right now, what the messages say, and sending them.

`evaluate` is a pure evaluation of the worker status, the month's LLM spending and old channel
subscription errors. `check_and_send` compares it with `settings.alerts_state` and sends through
the `urgent` route (anti-spam: one message per problem, a repeat no sooner than `ALERT_REPEAT`,
one "recovered" message). Texts have 1-3 lines, contain no secrets (`status["last_error"]["text"]`
is already redacted) and end with a link to the admin. The caller commits.
"""

import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.bot import BotError, send_message
from core.config import get_settings
from core.db.models import Channel
from core.db.settings import get_setting, set_setting
from core.llm_gateway.stats import month_spent
from core.secrets_box import SecretUnreadable
from core.telegram_setup import notify_target, send_via_target

log = logging.getLogger(__name__)

ALERTS_STATE_KEY = "alerts_state"
RECOVERED_SUFFIX = ":recovered"
_logged: set[str] = set()  # failure reasons already logged in this process

ALERT_REPEAT = timedelta(hours=6)  # the same bad event is repeated no sooner than this

EVENTS = ("telegram", "deepseek", "budget", "disk", "step_error", "subscription")
DISK_FREE_MIN_PCT = 15  # free space below this (percent) is a bad `disk` event
TELEGRAM_BAD = ("no_account", "not_authorized", "secret_unreadable")
STEP_SIG_TEXT_LIMIT = 100
# A channel subscription error older than this (by `subscription_at`) is a bad `subscription` event
SUBSCRIPTION_ALERT_AFTER = timedelta(hours=24)
SUBSCRIPTION_NAMES_LIMIT = 3  # channels named in the message; the rest are "…"

# Admin page the message links to: Telegram problems are fixed in /dev, the LLM key in /llm,
# subscriptions in /channels, the rest in /settings.
EVENT_PATH = {
    "telegram": "/dev",
    "deepseek": "/llm",
    "budget": "/settings",
    "disk": "/settings",
    "step_error": "/settings",
    "subscription": "/channels",
}

TELEGRAM_TEXTS = {
    "no_account": "Сбор постов остановлен: нет активного аккаунта Telegram.",
    "not_authorized": "Сбор постов остановлен: аккаунт Telegram не авторизован, войдите заново.",
    "secret_unreadable": (
        "Сбор постов остановлен: данные аккаунта Telegram не читаются, введите их заново."
    ),
}
RECOVERY_TEXTS = {
    "telegram": "Восстановлено: аккаунт Telegram снова работает, сбор постов идёт.",
    "deepseek": "Восстановлено: ключ LLM снова принимается.",
    "budget": "Восстановлено: месячный бюджет LLM больше не исчерпан.",
    "disk": "Восстановлено: на диске снова достаточно места.",
    "subscription": "Восстановлено: давних ошибок подписки на каналы больше нет.",
}


class Check(NamedTuple):
    """One event: `bad` now or not; `sig` tells one problem from another; `text` is for `bad`."""

    bad: bool
    sig: str
    text: str


def _link(event: str, admin_url: str) -> str:
    return admin_url.rstrip("/") + EVENT_PATH[event]


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def recovery_text(event: str, admin_url: str) -> str:
    """The "recovered" message; `step_error` has none (one message per new error, no recovery)."""
    if event not in RECOVERY_TEXTS:
        raise ValueError(f"No recovery message for event {event!r}")
    return f"{RECOVERY_TEXTS[event]}\n{_link(event, admin_url)}"


def _telegram(status: dict[str, Any], admin_url: str) -> Check:
    code = status.get("telegram")
    if code in TELEGRAM_BAD:
        return Check(True, code, f"{TELEGRAM_TEXTS[code]}\n{_link('telegram', admin_url)}")
    return Check(False, "", "")


def _deepseek(status: dict[str, Any], admin_url: str) -> Check:
    if status.get("deepseek") == "rejected":
        text = (
            f"Ключ LLM не принят: извлечение и сводки остановлены.\n{_link('deepseek', admin_url)}"
        )
        return Check(True, "rejected", text)
    return Check(False, "", "")


def _budget(session: Session, now: datetime, admin_url: str) -> Check:
    limit = float(get_setting(session, "monthly_limit_usd", 20))
    spent = month_spent(session, now)
    if spent >= limit:
        text = (
            f"Месячный бюджет LLM исчерпан: ${spent:.2f} из ${limit:.2f}. "
            "Обработка постов приостановлена до начала следующего месяца или до повышения лимита.\n"
            f"{_link('budget', admin_url)}"
        )
        return Check(True, "exceeded", text)
    return Check(False, "", "")


def _disk(status: dict[str, Any], admin_url: str) -> Check:
    pct = status.get("disk_free_pct")
    if isinstance(pct, bool) or not isinstance(pct, int | float) or pct >= DISK_FREE_MIN_PCT:
        return Check(False, "", "")  # no measurement (or an old status): nothing to report
    gb = status.get("disk_free_gb")
    size = f" ({gb:.1f} ГБ)" if isinstance(gb, int | float) and not isinstance(gb, bool) else ""
    text = (
        f"Мало места на диске сервера: свободно {pct:.1f}%{size}. "
        "Освободите место: старые бэкапы, `docker image prune`.\n"
        f"{_link('disk', admin_url)}"
    )
    return Check(True, "low", text)


def _step_error(status: dict[str, Any], admin_url: str) -> Check:
    error = status.get("last_error")
    if not isinstance(error, dict) or not error.get("step"):
        return Check(False, "", "")
    step = _one_line(error["step"])
    full = _one_line(error.get("text") or "")
    detail = full[:STEP_SIG_TEXT_LIMIT]
    text = f"Ошибка шага «{step}»: {detail}\n{_link('step_error', admin_url)}"
    # digits (ids, times, counters) change on every retry: they must not make a "new" error
    sig_detail = re.sub(r"\d+", "#", full)[:STEP_SIG_TEXT_LIMIT]
    return Check(True, f"{step}: {sig_detail}", text)


def _channel_name(channel: Channel) -> str:
    """`@username`, else the title, else `#id`: never the invite (it is not in `channels`)."""
    if channel.username:
        return f"@{channel.username}"
    if channel.title:
        return f"«{_one_line(channel.title)}»"
    return f"#{channel.id}"


def _subscription(session: Session, now: datetime, admin_url: str) -> Check:
    channels = list(
        session.scalars(
            select(Channel)
            .where(
                Channel.subscription == "error",
                Channel.subscription_at <= now - SUBSCRIPTION_ALERT_AFTER,
            )
            .order_by(Channel.id)
        )
    )
    if not channels:
        return Check(False, "", "")
    names = ", ".join(_channel_name(ch) for ch in channels[:SUBSCRIPTION_NAMES_LIMIT])
    if len(channels) > SUBSCRIPTION_NAMES_LIMIT:
        names += ", …"
    text = (
        f"Подписка на каналы не удаётся больше суток: {len(channels)} ({names}). "
        "Причина и кнопка «Повторить» — в списке каналов.\n"
        f"{_link('subscription', admin_url)}"
    )
    return Check(True, ",".join(str(ch.id) for ch in channels), text)


def evaluate(
    session: Session,
    status: dict[str, Any],
    now: datetime,
    admin_url: str | None = None,
) -> dict[str, Check]:
    """The state of every event. `admin_url` defaults to `settings.admin_url`."""
    base = admin_url if admin_url is not None else get_settings().admin_url
    return {
        "telegram": _telegram(status, base),
        "deepseek": _deepseek(status, base),
        "budget": _budget(session, now, base),
        "disk": _disk(status, base),
        "step_error": _step_error(status, base),
        "subscription": _subscription(session, now, base),
    }


def _log_once(reason: str, message: str, *args: Any) -> None:
    """Log a sending failure once per process (the check runs every tick)."""
    if reason in _logged:
        return
    _logged.add(reason)
    log.warning(message, *args)


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value)
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def _plan(
    event: str, check: Check, prev: dict[str, Any], now: datetime, admin_url: str
) -> tuple[str | None, dict[str, Any] | None]:
    """What to do for one event: (text to send or None, new state or None).

    The new state is written after a successful send (or at once when there is nothing to
    send). `(None, None)` means nothing changes.
    """
    was_bad = prev.get("state") == "bad"
    if check.bad:
        if was_bad and prev.get("sig") == check.sig:
            if event == "step_error":
                return None, None  # one message per new error text, no repeats
            sent_at = _parse_ts(prev.get("sent_at"))
            if sent_at is not None and now - sent_at < ALERT_REPEAT:
                return None, None
        return check.text, {"state": "bad", "sig": check.sig, "sent_at": now.isoformat()}
    if not was_bad:
        return None, None
    if event == "step_error":  # no "recovered" message: just forget the error
        return None, {"state": "ok", "sig": "", "sent_at": prev.get("sent_at")}
    return recovery_text(event, admin_url), {"state": "ok", "sig": "", "sent_at": now.isoformat()}


def check_and_send(
    session: Session,
    status: dict[str, Any],
    *,
    send: Callable[..., int] = send_message,
    now: datetime,
    admin_url: str | None = None,
) -> list[str]:
    """Send the urgent messages that are due; returns what was sent.

    An item is the event name (`telegram`) or `<event>:recovered` for the "recovered" message.
    `alerts_state` changes only after a successful send. No `urgent` route, an unreadable bot
    token or a `BotError` are logged once per process and change nothing, so the message goes
    out as soon as the problem is fixed. Never raises for sending problems; the caller commits.
    """
    base = admin_url if admin_url is not None else get_settings().admin_url
    state = dict(get_setting(session, ALERTS_STATE_KEY, {}) or {})
    sent: list[str] = []
    changed = False
    target = None
    target_loaded = False
    for event, check in evaluate(session, status, now, base).items():
        text, new_state = _plan(event, check, state.get(event) or {}, now, base)
        if new_state is None:
            continue
        if text is not None:
            if not target_loaded:
                target, target_loaded = notify_target(session, "urgent"), True
            if target is None:
                _log_once("no_route", "urgent alerts: no urgent route is set, message not sent")
                continue
            try:
                send_via_target(session, target, text, send=send)
            except (BotError, SecretUnreadable) as exc:
                # BotError text is already free of the token; SecretUnreadable has none
                _log_once("bot_error", "urgent alert not sent: %s", exc)
                continue
            sent.append(event if check.bad else event + RECOVERED_SUFFIX)
        state[event] = new_state
        changed = True
    if changed:
        set_setting(session, ALERTS_STATE_KEY, state)
    return sent
