from contextlib import nullcontext
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.collector.channels import (
    approve_review,
    archive_channel,
    history_finished,
    normalize_username,
    pause_channel,
    queue_channel,
    reject_review,
    request_pause,
    resume_channel,
    subtract_months,
    unarchive_channel,
    update_card,
)
from core.collector.cli import main
from core.db.models import Channel, Setting
from core.db.settings import set_setting
from core.metrics.store import active_metrics_for, create_metric

NOW = datetime(2026, 11, 9, 10, 30, tzinfo=UTC)


def test_subtract_months():
    assert subtract_months(NOW, 12) == datetime(2025, 11, 9, 10, 30, tzinfo=UTC)
    assert subtract_months(NOW, 10) == datetime(2026, 1, 9, 10, 30, tzinfo=UTC)
    assert subtract_months(NOW, 11) == datetime(2025, 12, 9, 10, 30, tzinfo=UTC)
    assert subtract_months(NOW, 1) == datetime(2026, 10, 9, 10, 30, tzinfo=UTC)


def test_subtract_months_clamps_day():
    day31 = datetime(2026, 3, 31, 8, 0, tzinfo=UTC)
    assert subtract_months(day31, 1) == datetime(2026, 2, 28, 8, 0, tzinfo=UTC)
    assert subtract_months(day31, 13) == datetime(2025, 2, 28, 8, 0, tzinfo=UTC)
    assert subtract_months(datetime(2024, 5, 31, tzinfo=UTC), 3) == datetime(
        2024, 2, 29, tzinfo=UTC
    )


def test_request_pause(db: Session):
    db.merge(Setting(key="request_pause_seconds", value=2.5))
    db.flush()
    assert request_pause(db) == 2.5
    db.merge(Setting(key="request_pause_seconds", value="bad"))
    db.flush()
    assert request_pause(db) == 1.0


# --- queue_channel -----------------------------------------------------------------------


def test_normalize_username():
    assert normalize_username("@Foo") == "Foo"
    assert normalize_username("https://t.me/foo/123?x=1") == "foo"
    assert normalize_username(" t.me/foo ") == "foo"


def test_queue_channel_creates_new_row(db: Session):
    result = queue_channel(db, "https://t.me/Some_Chan", 6, role="news", purpose="why")
    ch = result.channel
    assert result.created is True
    assert (ch.username, ch.status, ch.backfill_months) == ("some_chan", "new", 6)
    assert (ch.role_main, ch.purpose, ch.tg_id) == ("news", "why", None)
    assert ch.backfill_since is None
    assert queue_channel(db, "x_chan", 1, role="", purpose="").channel.role_main is None


def test_queue_channel_twice_no_duplicate(db: Session):
    first = queue_channel(db, "@Chan", 12, role="news")
    first.channel.status = "paused"
    db.flush()
    second = queue_channel(db, "chan", 3, role="other")
    assert second.created is False
    assert second.channel.id == first.channel.id
    assert (second.channel.status, second.channel.backfill_months) == ("paused", 12)
    assert second.channel.role_main == "news"
    assert db.scalar(select(func.count()).select_from(Channel)) == 1


def test_queue_channel_after_rejected_creates_new_row(db: Session):
    first = queue_channel(db, "@chan", 12).channel
    first.status = "rejected"
    db.flush()
    second = queue_channel(db, "@Chan", 6)
    assert second.created is True
    assert second.channel.id != first.id
    assert second.channel.status == "new"
    assert db.scalar(select(func.count()).select_from(Channel)) == 2
    assert queue_channel(db, "@chan", 1).created is False  # live one blocks again


@pytest.mark.parametrize("username", ["", "@", "abc", "1chan", "bad-name", "a" * 33, "кириллица"])
def test_queue_channel_bad_username(db: Session, username):
    with pytest.raises(ValueError, match="username"):
        queue_channel(db, username, 12)
    assert db.scalar(select(func.count()).select_from(Channel)) == 0


@pytest.mark.parametrize("months", [0, -3])
def test_queue_channel_bad_months(db: Session, months):
    with pytest.raises(ValueError, match="месяц"):
        queue_channel(db, "@chan", months)
    assert db.scalar(select(func.count()).select_from(Channel)) == 0


# --- CLI ---------------------------------------------------------------------------------


def test_cli_queues_channel_without_telegram(db: Session, capsys):
    """No collector, no Telegram settings: the CLI only writes a 'new' row."""
    argv = ["add-channel", "@Chan", "--months", "6", "--role", "news", "--purpose", "why"]
    assert main(argv, session_factory=lambda: nullcontext(db)) == 0
    ch = db.scalar(select(Channel).where(Channel.username == "chan"))
    assert (ch.status, ch.backfill_months, ch.role_main, ch.purpose, ch.tg_id) == (
        "new",
        6,
        "news",
        "why",
        None,
    )
    assert "поставлен в очередь, данные получит воркер" in capsys.readouterr().out

    # The second run reports it and creates no duplicate.
    assert main(["add-channel", "@Chan"], session_factory=lambda: nullcontext(db)) == 0
    assert "уже есть" in capsys.readouterr().out
    assert db.scalar(select(func.count()).select_from(Channel)) == 1


def test_cli_bad_input(db: Session, capsys):
    for argv in (["add-channel", "@x"], ["add-channel", "@Chan", "--months", "0"]):
        assert main(argv, session_factory=lambda: nullcontext(db)) == 1
        assert "Ошибка" in capsys.readouterr().err
    assert db.scalar(select(func.count()).select_from(Channel)) == 0


def test_channels_module_does_not_import_telegram():
    import subprocess
    import sys

    code = (
        "import sys, core.collector.channels as c; "
        "sys.exit('core.collector.telegram' in sys.modules or 'telethon' in sys.modules)"
    )
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


# --- analyze_only and the review decision -------------------------------------------------


def review_channel(db: Session, username="chan", **kw) -> Channel:
    ch = queue_channel(db, username, 1, analyze_only=True).channel
    ch.status = "review"
    ch.quick = {"counts": {"1": 5, "3": 20, "6": 40, "12": 90}, "sample": [], "suggestion": None}
    for key, value in kw.items():
        setattr(ch, key, value)
    db.flush()
    return ch


def test_queue_channel_analyze_only_flag(db: Session):
    ch = queue_channel(db, "@quick_one", 1, analyze_only=True).channel
    assert (ch.status, ch.analyze_only) == ("new", True)
    plain = queue_channel(db, "@plain_one", 1).channel
    assert plain.analyze_only is False
    again = queue_channel(db, "@quick_one", 6, analyze_only=False)
    assert again.created is False and again.channel.id == ch.id and again.channel.analyze_only


def test_approve_review_moves_to_backfill(db: Session):
    ch = review_channel(db, error="old")
    out = approve_review(db, ch, 6, "news", "why", NOW)
    assert out is ch
    assert ch.status == "backfill" and ch.error is None and ch.analyze_only is False
    assert ch.backfill_months == 6
    assert ch.backfill_since == datetime(2026, 5, 9, 10, 30, tzinfo=UTC)
    assert ch.backfill_total == 40
    assert (ch.role_main, ch.purpose) == ("news", "why")
    assert ch.quick is not None  # the sample stays for the profile step


def test_approve_review_empty_role_is_none(db: Session):
    ch = review_channel(db, role_main="old")
    approve_review(db, ch, 1, "", None, NOW)
    assert (ch.role_main, ch.purpose, ch.backfill_total) == (None, None, 5)


@pytest.mark.parametrize("months", [0, 2, 24, -1])
def test_approve_review_bad_period(db: Session, months):
    ch = review_channel(db)
    with pytest.raises(ValueError, match="1, 3, 6 или 12"):
        approve_review(db, ch, months, None, None, NOW)
    assert ch.status == "review"


@pytest.mark.parametrize("status", ["new", "active", "rejected", "backfill"])
def test_approve_and_reject_review_need_review_status(db: Session, status):
    ch = review_channel(db, status=status)
    with pytest.raises(ValueError, match="быстрого анализа"):
        approve_review(db, ch, 3, None, None, NOW)
    with pytest.raises(ValueError, match="быстрого анализа"):
        reject_review(db, ch)
    assert ch.status == status


def test_reject_review(db: Session):
    ch = review_channel(db)
    assert reject_review(db, ch) is ch
    assert (ch.status, ch.error) == ("rejected", "Отклонён после быстрого анализа")
    assert queue_channel(db, "chan", 1).created is True  # a rejected one does not block


# --- pause / resume / archive / unarchive -------------------------------------------------


def status_channel(db: Session, status: str, **kw) -> Channel:
    ch = queue_channel(db, "chan", 1).channel
    ch.status = status
    for key, value in kw.items():
        setattr(ch, key, value)
    db.flush()
    return ch


@pytest.mark.parametrize("status", ["backfill", "active"])
def test_pause_channel(db: Session, status):
    ch = status_channel(db, status)
    assert pause_channel(db, ch) is ch
    assert ch.status == "paused"


@pytest.mark.parametrize("status", ["new", "review", "paused", "archived", "rejected"])
def test_pause_channel_other_statuses(db: Session, status):
    ch = status_channel(db, status)
    with pytest.raises(ValueError, match="на паузу"):
        pause_channel(db, ch)
    assert ch.status == status


@pytest.mark.parametrize(("last_polled_at", "expected"), [(NOW, "active"), (None, "backfill")])
def test_resume_channel_active_or_backfill(db: Session, last_polled_at, expected):
    ch = status_channel(db, "paused", last_polled_at=last_polled_at)
    assert resume_channel(db, ch) is ch
    assert ch.status == expected


@pytest.mark.parametrize("status", ["new", "review", "backfill", "active", "archived", "rejected"])
def test_resume_channel_other_statuses(db: Session, status):
    ch = status_channel(db, status)
    with pytest.raises(ValueError, match="Возобновить"):
        resume_channel(db, ch)
    assert ch.status == status


@pytest.mark.parametrize("status", ["review", "backfill", "active", "paused"])
def test_archive_channel(db: Session, status):
    ch = status_channel(db, status)
    assert archive_channel(db, ch) is ch
    assert ch.status == "archived"


@pytest.mark.parametrize("status", ["new", "archived", "rejected"])
def test_archive_channel_other_statuses(db: Session, status):
    ch = status_channel(db, status)
    with pytest.raises(ValueError, match="В архив"):
        archive_channel(db, ch)
    assert ch.status == status


def test_unarchive_channel_to_paused(db: Session):
    ch = status_channel(db, "archived", last_polled_at=NOW)
    assert unarchive_channel(db, ch) is ch
    assert ch.status == "paused"
    resume_channel(db, ch)
    assert ch.status == "active"  # the finished history is kept


def test_unarchive_analyze_only_channel_to_review(db: Session):
    ch = review_channel(db)
    archive_channel(db, ch)
    assert unarchive_channel(db, ch) is ch
    assert ch.status == "review"


@pytest.mark.parametrize("status", ["new", "review", "backfill", "active", "paused", "rejected"])
def test_unarchive_channel_other_statuses(db: Session, status):
    ch = status_channel(db, status)
    with pytest.raises(ValueError, match="не в архиве"):
        unarchive_channel(db, ch)
    assert ch.status == status


def test_history_finished():
    assert history_finished(Channel(status="active"))
    assert history_finished(Channel(status="paused", last_polled_at=NOW))
    assert not history_finished(Channel(status="paused"))
    assert not history_finished(Channel(status="backfill", last_polled_at=NOW))


def test_queue_channel_returns_archived_channel(db: Session):
    ch = status_channel(db, "archived")
    again = queue_channel(db, "@Chan", 6)
    assert again.created is False
    assert again.channel.id == ch.id and again.channel.status == "archived"
    assert db.scalar(select(func.count()).select_from(Channel)) == 1


# ---- update_card ----


def card_channel(db: Session, **kw) -> Channel:
    set_setting(db, "roles", ["Аналитик", "Новости", "Блогер"])
    set_setting(db, "schools", ["Реалисты", "Либералы"])
    set_setting(db, "sides", ["Запад", "Восток"])
    ch = Channel(tg_id=7001, username="card_chan", status="active", **kw)
    db.add(ch)
    db.flush()
    return ch


def test_update_card_saves_values(db: Session):
    ch = card_channel(db)
    out = update_card(
        db,
        ch,
        role_main="Аналитик",
        role_extra=" Новости ",
        purpose=" следить за рынком ",
        side="запад",
        school="Реалисты",
        side_code=" Запад ",
    )
    assert out is ch
    db.expire(ch)
    assert (ch.role_main, ch.role_extra, ch.purpose, ch.side, ch.school, ch.side_code) == (
        "Аналитик",
        "Новости",
        "следить за рынком",
        "запад",
        "Реалисты",
        "Запад",
    )


def test_update_card_empty_values_become_null(db: Session):
    ch = card_channel(
        db,
        role_main="Аналитик",
        role_extra="Новости",
        purpose="x",
        side="y",
        school="Реалисты",
        side_code="Восток",
    )
    update_card(
        db, ch, role_main="", role_extra=None, purpose="  ", side="", school="", side_code=""
    )
    assert (ch.role_main, ch.role_extra, ch.purpose, ch.side, ch.school, ch.side_code) == (
        None,
    ) * 6


def test_update_card_truncates_texts_to_200(db: Session):
    ch = card_channel(db)
    update_card(
        db,
        ch,
        role_main=None,
        role_extra=None,
        purpose="ц" * 300,
        side="с" * 201,
        school=None,
        side_code=None,
    )
    assert ch.purpose == "ц" * 200 and ch.side == "с" * 200


@pytest.mark.parametrize(
    ("field", "value", "text"),
    [
        ("role_main", "Нет такой", "Основной роли"),
        ("role_extra", "Нет такой", "Дополнительной роли"),
        ("school", "Нет такой", "школы"),
        ("side_code", "Нет такой", "Такой стороны нет в настройках."),
    ],
)
def test_update_card_rejects_unknown_and_changes_nothing(db: Session, field, value, text):
    ch = card_channel(
        db, role_main="Блогер", purpose="old", side="s", school="Либералы", side_code="Восток"
    )
    values = {"role_main": "Аналитик", "role_extra": None, "purpose": "new", "side": "n"}
    values |= {"school": "Реалисты", "side_code": "Запад", field: value}
    with pytest.raises(ValueError, match=text):
        update_card(db, ch, **values)
    assert (ch.role_main, ch.role_extra, ch.purpose, ch.side, ch.school, ch.side_code) == (
        "Блогер",
        None,
        "old",
        "s",
        "Либералы",
        "Восток",
    )


def test_update_card_new_role_changes_active_metrics(db: Session):
    ch = card_channel(db, role_main="Аналитик")
    create_metric(
        db,
        code="card_news_only",
        name="Тон",
        instruction="Оцени тон",
        type="scale",
        params={"min": 1, "max": 5},
        applies_to={"roles": ["Новости"]},
        status="active",
    )
    assert "card_news_only" not in {m.code for m in active_metrics_for(db, ch)}
    update_card(
        db,
        ch,
        role_main="Новости",
        role_extra=None,
        purpose=None,
        side=None,
        school=None,
        side_code=None,
    )
    assert "card_news_only" in {m.code for m in active_metrics_for(db, ch)}


# --- desired subscription in the admin transitions -----------------------------------------


def private_channel(db: Session, status: str, subscription: str, **kw) -> Channel:
    ch = Channel(username=None, status=status, backfill_months=1, subscription=subscription, **kw)
    db.add(ch)
    db.flush()
    return ch


def test_approve_review_public_wants_join(db: Session):
    ch = review_channel(db)
    assert ch.subscription == "none"
    approve_review(db, ch, 3, None, None, NOW)
    assert (ch.subscription, ch.subscription_error) == ("want_join", None)


@pytest.mark.parametrize("subscription", ["joined", "pending", "want_join", "error"])
def test_approve_review_private_keeps_subscription(db: Session, subscription):
    ch = private_channel(db, "review", subscription, analyze_only=True)
    approve_review(db, ch, 3, None, None, NOW)
    assert (ch.status, ch.subscription) == ("backfill", subscription)


LEAVE_CASES = [
    ("joined", "want_leave"),
    ("pending", "want_leave"),
    ("want_join", "none"),
    ("error", "none"),
    ("none", "none"),
]


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize(("before", "after"), LEAVE_CASES)
def test_reject_review_leaves(db: Session, private, before, after):
    if private:
        ch = private_channel(db, "review", before, tg_id=1001, analyze_only=True)
    else:
        ch = review_channel(db, subscription=before, tg_id=1001)
    if before == "error":
        ch.subscription_error = "Канал закрыт для аккаунта (удалили или заблокировали)"
    reject_review(db, ch)
    assert ch.status == "rejected"
    assert (ch.subscription, ch.subscription_error) == (after, None)


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize(("before", "after"), LEAVE_CASES)
def test_archive_channel_leaves(db: Session, private, before, after):
    if private:
        ch = private_channel(db, "active", before, tg_id=1001)
    else:
        ch = status_channel(db, "active", subscription=before, tg_id=1001)
    archive_channel(db, ch)
    assert ch.status == "archived"
    assert (ch.subscription, ch.subscription_error) == (after, None)


def test_archive_channel_keeps_membership_held_by_another_row(db: Session):
    other = private_channel(db, "rejected", "joined", tg_id=1001)
    ch = status_channel(db, "active", subscription="joined", tg_id=1001)
    archive_channel(db, ch)
    assert (ch.subscription, other.subscription) == ("none", "joined")


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("before", ["none", "want_leave", "error"])
def test_unarchive_channel_to_paused_wants_join(db: Session, private, before):
    if private:
        ch = private_channel(db, "archived", before)
    else:
        ch = status_channel(db, "archived", subscription=before)
    unarchive_channel(db, ch)
    assert (ch.status, ch.subscription, ch.subscription_error) == ("paused", "want_join", None)


@pytest.mark.parametrize(("private", "expected"), [(False, "none"), (True, "want_join")])
def test_unarchive_channel_to_review(db: Session, private, expected):
    """A public 'review' channel is read without the subscription; a private one needs it."""
    if private:
        ch = private_channel(db, "archived", "none", analyze_only=True)
    else:
        ch = review_channel(db)
        archive_channel(db, ch)
    unarchive_channel(db, ch)
    assert (ch.status, ch.subscription) == ("review", expected)


def test_unarchive_channel_keeps_joined(db: Session):
    ch = status_channel(db, "archived", subscription="joined")
    unarchive_channel(db, ch)
    assert ch.subscription == "joined"


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("subscription", ["none", "want_join", "joined", "pending", "error"])
def test_pause_and_resume_keep_subscription(db: Session, private, subscription):
    if private:
        ch = private_channel(db, "active", subscription, last_polled_at=NOW)
    else:
        ch = status_channel(db, "active", subscription=subscription, last_polled_at=NOW)
    pause_channel(db, ch)
    assert ch.subscription == subscription
    resume_channel(db, ch)
    assert (ch.status, ch.subscription) == ("active", subscription)
