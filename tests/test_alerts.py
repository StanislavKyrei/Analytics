import hashlib
import hmac
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import pytest
from pydantic import SecretStr
from sqlalchemy import text

from core import alerts
from core.alerts import ALERT_REPEAT, EVENTS, check_and_send, evaluate, recovery_text
from core.bot import BotError
from core.collector.subscriptions import save_invite
from core.config import Settings
from core.db.models import Channel, LlmUsage, TgBot
from core.db.settings import get_setting, set_setting
from core.telegram_setup import create_bot, create_target, set_notify_route
from core.worker_status import build_status

NOW = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
URL = "http://admin.example:8000/"


def status(**over):
    base = {"telegram": "ok", "deepseek": "ok", "last_error": None}
    base.update(over)
    return base


def usage(db, cost, ts=NOW):
    db.add(
        LlmUsage(
            ts=ts,
            purpose="extraction",
            priority="daily",
            model="m",
            input_tokens=0,
            cached_tokens=0,
            output_tokens=0,
            cost_usd=cost,
            ok=True,
        )
    )
    db.flush()


def run(db, st, admin_url=URL):
    return evaluate(db, st, NOW, admin_url=admin_url)


def assert_text(text, path):
    lines = text.split("\n")
    assert 1 <= len(lines) <= 3
    assert lines[-1] == "http://admin.example:8000" + path


def test_all_ok(db):
    set_setting(db, "monthly_limit_usd", 20)
    result = run(db, status())
    assert set(result) == set(EVENTS)
    assert not any(c.bad for c in result.values())


@pytest.mark.parametrize("code", ["no_account", "not_authorized", "secret_unreadable"])
def test_telegram_bad(db, code):
    check = run(db, status(telegram=code))["telegram"]
    assert check.bad
    assert check.sig == code
    assert_text(check.text, "/dev")


def test_telegram_ok_and_missing(db):
    assert not run(db, status(telegram="ok"))["telegram"].bad
    assert not run(db, {})["telegram"].bad


def test_deepseek(db):
    bad = run(db, status(deepseek="rejected"))["deepseek"]
    assert bad.bad
    assert_text(bad.text, "/llm")
    assert bad.text.startswith("Ключ LLM не принят")
    assert not run(db, status(deepseek="no_key"))["deepseek"].bad
    assert not run(db, status(deepseek="ok"))["deepseek"].bad


def test_budget_over_limit(db):
    set_setting(db, "monthly_limit_usd", 5)
    usage(db, 4.99)
    assert not run(db, status())["budget"].bad
    usage(db, 0.01)
    check = run(db, status())["budget"]
    assert check.bad
    assert_text(check.text, "/settings")
    assert "$5.00" in check.text
    assert check.text.startswith("Месячный бюджет LLM исчерпан")


def test_budget_counts_only_current_month(db):
    set_setting(db, "monthly_limit_usd", 5)
    usage(db, 100, ts=datetime(2026, 10, 31, 23, 0, tzinfo=UTC))
    assert not run(db, status())["budget"].bad


def test_budget_default_limit(db):
    db.execute(text("DELETE FROM settings WHERE key = 'monthly_limit_usd'"))
    usage(db, 19.9)
    assert not run(db, status())["budget"].bad
    usage(db, 0.1)
    assert run(db, status())["budget"].bad


def test_disk_threshold(db):
    low = run(db, status(disk_free_pct=14.9, disk_free_gb=5.5))["disk"]
    assert low.bad and low.sig == "low"
    assert "свободно 14.9% (5.5 ГБ)" in low.text
    assert "docker image prune" in low.text
    assert_text(low.text, "/settings")
    assert not run(db, status(disk_free_pct=15, disk_free_gb=5.5))["disk"].bad
    assert not run(db, status(disk_free_pct=15.0))["disk"].bad
    assert not run(db, status(disk_free_pct=None))["disk"].bad
    assert not run(db, status())["disk"].bad  # old status without the field
    assert not run(db, status(disk_free_pct="3"))["disk"].bad
    assert run(db, status(disk_free_pct=0))["disk"].bad


def test_disk_text_without_gb(db):
    assert "свободно 9.0%." in run(db, status(disk_free_pct=9))["disk"].text


def test_step_error_sig_and_text(db):
    err = {"step": "digest", "text": "boom\nsecond line " + "x" * 300, "at": NOW.isoformat()}
    check = run(db, status(last_error=err))["step_error"]
    assert check.bad
    assert check.sig == ("digest: " + " ".join(err["text"].split())[:100])
    assert_text(check.text, "/settings")
    assert "«digest»" in check.text


def test_step_error_sig_differs(db):
    a = run(db, status(last_error={"step": "digest", "text": "one"}))["step_error"]
    b = run(db, status(last_error={"step": "digest", "text": "two"}))["step_error"]
    c = run(db, status(last_error={"step": "extraction", "text": "one"}))["step_error"]
    assert len({a.sig, b.sig, c.sig}) == 3
    same = run(db, status(last_error={"step": "digest", "text": "one"}))["step_error"]
    assert same.sig == a.sig


def test_step_error_sig_ignores_digits_text_keeps_them(db):
    a = run(db, status(last_error={"step": "digest", "text": "HTTP 502 request 8f3a at 12:01"}))
    b = run(db, status(last_error={"step": "digest", "text": "HTTP 502 request 8f3a at 12:02"}))
    a, b = a["step_error"], b["step_error"]
    assert a.sig == b.sig
    assert "12:01" in a.text
    assert "12:02" in b.text
    other = run(db, status(last_error={"step": "digest", "text": "HTTP connection reset"}))
    assert other["step_error"].sig != a.sig


def test_step_error_changing_numbers_send_one_message(db, target):
    send = Sender()
    err1 = {"step": "digest", "text": "HTTP 502 request 8f3a at 12:01"}
    err2 = {"step": "digest", "text": "HTTP 502 request 8f3a at 12:02"}
    assert go(db, send, status(last_error=err1)) == ["step_error"]
    assert go(db, send, status(last_error=err2), NOW + 13 * H) == []


def sub_error(db, username, at=NOW - 25 * timedelta(hours=1), title=None, state="error"):
    channel = Channel(
        username=username,
        title=title,
        status="active" if username else "new",
        subscription=state,
        subscription_error="Инвайт-ссылка истекла или неверна — нужна новая ссылка",
        subscription_at=at,
    )
    db.add(channel)
    db.flush()
    return channel


def test_subscription_error_older_than_a_day(db):
    assert not run(db, status())["subscription"].bad
    first = sub_error(db, "alpha")
    second = sub_error(db, None, title="Закрытый\nканал")
    check = run(db, status())["subscription"]
    assert check.bad
    assert check.sig == f"{first.id},{second.id}"
    assert_text(check.text, "/channels")
    assert "2 (@alpha, «Закрытый канал»)" in check.text
    assert "«Повторить»" in check.text


def test_subscription_error_younger_than_a_day_is_not_an_event(db):
    sub_error(db, "fresh", at=NOW - timedelta(hours=23, minutes=59))
    sub_error(db, "nodate", at=None)
    sub_error(db, "fine", state="joined")
    assert not run(db, status())["subscription"].bad
    edge = sub_error(db, "edge", at=NOW - timedelta(hours=24))
    assert run(db, status())["subscription"].sig == str(edge.id)


def test_subscription_text_names_three_and_has_no_invite(db):
    ids = [sub_error(db, f"ch{i}").id for i in range(4)]
    private = sub_error(db, None)
    save_invite(db, private, "SECRETinviteHASH")
    check = run(db, status())["subscription"]
    assert check.sig == ",".join(str(i) for i in sorted([*ids, private.id]))
    assert "5 (@ch0, @ch1, @ch2, …)" in check.text
    assert "SECRETinviteHASH" not in check.text
    assert len(check.text.split("\n")) <= 3


def test_step_error_absent(db):
    assert not run(db, status(last_error=None))["step_error"].bad
    assert not run(db, status(last_error="broken"))["step_error"].bad


def test_default_admin_url_from_settings(db, monkeypatch):
    monkeypatch.setattr(
        "core.alerts.get_settings", lambda: type("S", (), {"admin_url": "http://h"})
    )
    check = evaluate(db, status(telegram="no_account"), NOW)["telegram"]
    assert check.text.endswith("http://h/dev")


@pytest.mark.parametrize(
    ("event", "path"),
    [
        ("telegram", "/dev"),
        ("deepseek", "/llm"),
        ("budget", "/settings"),
        ("disk", "/settings"),
        ("subscription", "/channels"),
    ],
)
def test_recovery_text(event, path):
    text = recovery_text(event, URL)
    assert text.startswith("Восстановлено")
    assert "DeepSeek" not in text
    assert_text(text, path)


def test_recovery_texts_say_llm():
    assert recovery_text("deepseek", URL).startswith("Восстановлено: ключ LLM снова принимается.")
    assert "бюджет LLM" in recovery_text("budget", URL)


def test_recovery_text_step_error_has_none():
    with pytest.raises(ValueError):
        recovery_text("step_error", URL)


def test_texts_have_no_secrets(db):
    # the step text is already redacted by the worker; the alert adds only fixed words and the link
    err = {"step": "collector", "text": "bad ***", "at": NOW.isoformat()}
    set_setting(db, "monthly_limit_usd", 0)
    sub_error(db, None)
    result = run(
        db,
        status(
            telegram="not_authorized",
            deepseek="rejected",
            disk_free_pct=1.0,
            disk_free_gb=0.4,
            last_error=err,
        ),
    )
    assert all(c.bad for c in result.values())
    for check in result.values():
        assert "DeepSeek" not in check.text
        assert "api_hash" not in check.text
        assert "session" not in check.text.lower()
        assert len(check.text.split("\n")) <= 3
    assert "bad ***" in result["step_error"].text


def test_step_error_text_has_no_secret_values(db):
    password = "p@ss/w:rd"
    settings = Settings(
        database_url=SecretStr(f"postgresql+psycopg://u:{quote(password, safe='')}@h/d"),
        postgres_password=SecretStr("fake-pg-password"),
        secrets_key=SecretStr("fake-secrets-key"),
    )
    derived = hmac.new(b"fake-pg-password", b"geo-analytics/mcp_reader", hashlib.sha256)
    leaks = [quote(password, safe=""), "fake-secrets-key", derived.hexdigest()]
    raw = "failed: " + " | ".join(leaks)
    built = build_status(
        settings, db, telegram="ok", auth_failed=False, last_error=("digest", raw), now=NOW
    )
    check = run(db, status(last_error=built["last_error"]))["step_error"]
    assert check.bad
    for leak in leaks:
        assert leak not in check.text
        assert leak not in check.sig


# --- check_and_send ---

TOKEN = "123:secret-token"
H = timedelta(hours=1)


class Sender:
    """Fake `send`: records (chat_id, text, token); `fail` makes it raise BotError."""

    def __init__(self):
        self.calls = []
        self.fail = False

    def __call__(self, chat_id, text, *, token, client=None):
        if self.fail:
            raise BotError("Bot API: chat not found")
        self.calls.append((chat_id, text, token))
        return 1


@pytest.fixture(autouse=True)
def _reset_logged():
    alerts._logged.clear()


def add_route(db, chat_id="-100500", route="urgent"):
    bot = create_bot(db, title="Бот", token=TOKEN, username="b")
    target = create_target(db, kind="notify", chat_id=chat_id, title="Алерты", bot_id=bot.id)
    set_notify_route(db, route, target.id)
    return target


@pytest.fixture
def target(db):
    set_setting(db, "monthly_limit_usd", 20)
    return add_route(db)


def go(db, send, st, at=NOW):
    return check_and_send(db, st, send=send, now=at, admin_url=URL)


def state(db):
    return get_setting(db, "alerts_state", {})


def test_ok_to_bad_sends_one_message(db, target):
    send = Sender()
    assert go(db, send, status(telegram="not_authorized")) == ["telegram"]
    assert len(send.calls) == 1
    chat_id, text_, token = send.calls[0]
    assert (chat_id, token) == ("-100500", TOKEN)
    assert_text(text_, "/dev")
    assert state(db)["telegram"] == {
        "state": "bad",
        "sig": "not_authorized",
        "sent_at": NOW.isoformat(),
    }
    assert "deepseek" not in state(db)


def test_all_ok_sends_nothing_and_writes_nothing(db, target):
    send = Sender()
    assert go(db, send, status()) == []
    assert send.calls == []
    assert get_setting(db, "alerts_state") is None


def test_same_bad_silent_for_an_hour_then_repeats_after_six(db, target):
    send = Sender()
    st = status(telegram="no_account")
    go(db, send, st)
    assert go(db, send, st, NOW + H) == []
    assert go(db, send, st, NOW + ALERT_REPEAT - timedelta(seconds=1)) == []
    assert len(send.calls) == 1
    later = NOW + 6 * H
    assert go(db, send, st, later) == ["telegram"]
    assert len(send.calls) == 2
    assert state(db)["telegram"]["sent_at"] == later.isoformat()
    # the repeat window starts from the last message
    assert go(db, send, st, later + H) == []


def test_different_sig_sends_at_once(db, target):
    send = Sender()
    go(db, send, status(telegram="no_account"))
    assert go(db, send, status(telegram="not_authorized"), NOW + H) == ["telegram"]
    assert len(send.calls) == 2
    assert state(db)["telegram"]["sig"] == "not_authorized"


def test_bad_to_ok_sends_recovery_once(db, target):
    send = Sender()
    go(db, send, status(deepseek="rejected"))
    assert go(db, send, status(), NOW + H) == ["deepseek:recovered"]
    assert send.calls[-1][1].startswith("Восстановлено")
    assert state(db)["deepseek"]["state"] == "ok"
    assert go(db, send, status(), NOW + 2 * H) == []
    assert len(send.calls) == 2
    # a new problem after recovery is a new message
    assert go(db, send, status(deepseek="rejected"), NOW + 3 * H) == ["deepseek"]


def test_budget_event(db, target):
    send = Sender()
    set_setting(db, "monthly_limit_usd", 0)
    assert go(db, send, status()) == ["budget"]
    assert_text(send.calls[0][1], "/settings")
    set_setting(db, "monthly_limit_usd", 20)
    assert go(db, send, status(), NOW + H) == ["budget:recovered"]


def test_disk_event_antispam_and_recovery(db, target):
    send = Sender()
    low = status(disk_free_pct=10.0, disk_free_gb=4.0)
    assert go(db, send, low) == ["disk"]
    assert go(db, send, low, NOW + H) == []
    assert go(db, send, low, NOW + ALERT_REPEAT - timedelta(seconds=1)) == []
    assert go(db, send, low, NOW + 6 * H) == ["disk"]
    assert len(send.calls) == 2
    assert go(db, send, status(disk_free_pct=40.0), NOW + 7 * H) == ["disk:recovered"]
    assert send.calls[-1][1].startswith("Восстановлено: на диске снова достаточно места.")
    assert state(db)["disk"]["state"] == "ok"
    assert go(db, send, status(disk_free_pct=40.0), NOW + 8 * H) == []
    # an unmeasured disk is not a problem and sends nothing
    assert go(db, send, status(disk_free_pct=None), NOW + 9 * H) == []
    assert len(send.calls) == 3


def test_subscription_event_antispam_and_recovery(db, target):
    send = Sender()
    channel = sub_error(db, "alpha")
    assert go(db, send, status()) == ["subscription"]
    assert_text(send.calls[0][1], "/channels")
    assert state(db)["subscription"]["sig"] == str(channel.id)
    # the same channels: no message until ALERT_REPEAT
    assert go(db, send, status(), NOW + H) == []
    assert go(db, send, status(), NOW + ALERT_REPEAT - timedelta(seconds=1)) == []
    assert len(send.calls) == 1
    # one more old error is another problem: a message at once
    sub_error(db, "beta")
    assert go(db, send, status(), NOW + 2 * H) == ["subscription"]
    # "Повторить" moves both out of `error`: one recovery message
    db.execute(text("UPDATE channels SET subscription = 'want_join' WHERE subscription = 'error'"))
    assert go(db, send, status(), NOW + 3 * H) == ["subscription:recovered"]
    assert send.calls[-1][1].startswith("Восстановлено")
    assert go(db, send, status(), NOW + 4 * H) == []
    assert len(send.calls) == 3


def test_step_error_once_per_sig_no_repeat_no_recovery(db, target):
    send = Sender()
    err = {"step": "digest", "text": "boom", "at": NOW.isoformat()}
    assert go(db, send, status(last_error=err)) == ["step_error"]
    assert go(db, send, status(last_error=err), NOW + 12 * H) == []
    err2 = {"step": "digest", "text": "other", "at": NOW.isoformat()}
    assert go(db, send, status(last_error=err2), NOW + 13 * H) == ["step_error"]
    assert len(send.calls) == 2
    assert state(db)["step_error"]["sig"] == "digest: other"
    # error gone: the state becomes ok silently
    assert go(db, send, status(), NOW + 14 * H) == []
    assert len(send.calls) == 2
    assert state(db)["step_error"]["state"] == "ok"
    # the same error showing up again is reported again
    assert go(db, send, status(last_error=err2), NOW + 15 * H) == ["step_error"]


def test_no_route_sends_nothing_keeps_state_then_sends(db, caplog):
    set_setting(db, "monthly_limit_usd", 20)
    send = Sender()
    st = status(telegram="no_account")
    with caplog.at_level("WARNING", logger="core.alerts"):
        assert go(db, send, st) == []
        assert go(db, send, st, NOW + H) == []
    assert send.calls == []
    assert get_setting(db, "alerts_state") is None
    assert len([r for r in caplog.records if r.name == "core.alerts"]) == 1  # logged once
    add_route(db, chat_id="-7")
    assert go(db, send, st, NOW + 2 * H) == ["telegram"]
    assert len(send.calls) == 1


def test_digest_route_is_not_urgent(db):
    set_setting(db, "monthly_limit_usd", 20)
    add_route(db, route="digest")
    send = Sender()
    assert go(db, send, status(telegram="no_account")) == []
    assert send.calls == []


def test_bot_error_not_raised_state_unchanged_then_retry(db, target, caplog):
    send = Sender()
    send.fail = True
    st = status(telegram="no_account")
    with caplog.at_level("WARNING", logger="core.alerts"):
        assert go(db, send, st) == []
        assert go(db, send, st, NOW + H) == []
    assert get_setting(db, "alerts_state") is None
    records = [r for r in caplog.records if r.name == "core.alerts"]
    assert len(records) == 1
    assert TOKEN not in records[0].getMessage()
    assert "-100500" not in records[0].getMessage()
    send.fail = False
    assert go(db, send, st, NOW + 2 * H) == ["telegram"]


def test_bot_error_on_recovery_keeps_bad_state(db, target):
    send = Sender()
    go(db, send, status(telegram="no_account"))
    send.fail = True
    assert go(db, send, status(), NOW + H) == []
    assert state(db)["telegram"]["state"] == "bad"
    send.fail = False
    assert go(db, send, status(), NOW + 2 * H) == ["telegram:recovered"]


def test_unreadable_bot_token_is_not_raised(db, target, caplog):
    db.get(TgBot, target.bot_id).token_enc = "garbage"
    db.flush()
    send = Sender()
    with caplog.at_level("WARNING", logger="core.alerts"):
        assert go(db, send, status(telegram="no_account")) == []
    assert send.calls == []
    assert get_setting(db, "alerts_state") is None
    assert "garbage" not in caplog.text


def test_events_are_independent(db, target):
    send = Sender()
    go(db, send, status(telegram="no_account"))
    sent = go(db, send, status(telegram="no_account", deepseek="rejected"), NOW + H)
    assert sent == ["deepseek"]
    assert set(state(db)) == {"telegram", "deepseek"}
