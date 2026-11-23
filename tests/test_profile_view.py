import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, event, func, select

from core.db.models import Channel, ChannelView, Extraction, Post, Prompt, PromptSnapshot, Setting
from core.db.settings import get_setting, set_setting
from core.llm_gateway import (
    BudgetExceeded,
    LLMAuthError,
    LLMBadResponse,
    LLMError,
    LLMRejected,
    LLMResult,
    PeakHoursDeferred,
)
from core.profile import view
from core.profile.view import (
    DEFAULT_SCHEDULE,
    TEXT_MAX,
    VIEW_MAX_CLAIMS,
    VIEW_MAX_POSTS,
    VIEW_MAX_THESES,
    VIEW_RETRY_PAUSE,
    ViewInput,
    ViewSchemaError,
    build_view,
    build_view_input,
    channel_view_step,
    due_week_slot,
    parse_view,
    view_schedule,
)

NOW = datetime(2026, 11, 23, 6, 0, tzinfo=UTC)
SNAPSHOT = "profile-view-test"
_counter = {"n": 0}


def _channel(db, role_main=None) -> Channel:
    _counter["n"] += 1
    channel = Channel(status="active", username=f"vwch{_counter['n']}", title=f"К{_counter['n']}")
    channel.role_main = role_main
    db.add(channel)
    db.flush()
    return channel


def _snapshot(db) -> None:
    if db.get(PromptSnapshot, SNAPSHOT) is None:
        db.add(PromptSnapshot(hash=SNAPSHOT, text="p"))
        db.flush()


def _post(db, channel, hours_ago=1, claims=None, skip=False, **fields) -> Post:
    """A `done` post with a current extraction; `claims` — list of (text, quote_ok)."""
    _counter["n"] += 1
    when = NOW - timedelta(hours=hours_ago)
    post = Post(
        channel_id=channel.id,
        tg_msg_id=_counter["n"],
        text="text",
        date=when,
        created_at=when,
        status=fields.pop("status", "done"),
        **fields,
    )
    db.add(post)
    db.flush()
    _snapshot(db)
    data = {
        "summary": f"Итог {post.id}",
        "claims": [
            {"id": f"c{i}", "kind": "fact", "text": text, "quote_ok": ok, "origin": "own"}
            for i, (text, ok) in enumerate(claims or [])
        ],
    }
    if skip:
        data["skip"] = True
    db.add(Extraction(post_id=post.id, snapshot_hash=SNAPSHOT, model="m", data=data))
    db.flush()
    return post


def _view(db, channel, theses, created_at=NOW - timedelta(days=7)) -> ChannelView:
    _snapshot(db)
    row = ChannelView(
        channel_id=channel.id,
        period_from=created_at - timedelta(days=7),
        period_to=created_at,
        content={"summary": "s", "theses": theses, "forecasts": [], "tone": ""},
        model="m",
        snapshot_hash=SNAPSHOT,
        created_at=created_at,
    )
    db.add(row)
    db.flush()
    return row


def _thesis(text, status="same"):
    return {"text": text, "post_ids": [], "status": status, "prev_text": None}


def test_input_filters_posts(db):
    channel = _channel(db, role_main="аналитика")
    other = _channel(db)
    good = _post(db, channel, hours_ago=2)
    forwarded = _post(db, channel, hours_ago=3, fwd_from_chat_id=-100123)
    _post(db, channel, skip=True)
    _post(db, channel, deleted_at=NOW)
    _post(db, channel, origin_post_id=_post(db, other).id)
    _post(db, channel, status="new")
    _post(db, channel, hours_ago=24 * 7 + 1)
    _post(db, channel, hours_ago=-1)
    _post(db, other)

    view_input = build_view_input(db, channel, NOW)

    data = view_input.data
    assert [p["post_id"] for p in data["posts"]] == [good.id, forwarded.id]
    assert data["posts"][0] == {
        "post_id": good.id,
        "date": good.date.isoformat(),
        "summary": f"Итог {good.id}",
        "claims": [],
    }
    assert data["posts"][1]["forwarded"] is True
    assert data["channel"] == {"title": channel.title, "role_main": "аналитика"}
    assert data["period"] == {
        "from": (NOW - timedelta(days=7)).isoformat(),
        "to": NOW.isoformat(),
    }
    assert data["previous"] == []
    assert view_input.left_posts == 0


def test_input_empty_channel(db):
    view_input = build_view_input(db, _channel(db), NOW)
    assert view_input.data["posts"] == []
    assert view_input.left_posts == 0


def test_input_claims_only_quote_ok_and_limited(db):
    channel = _channel(db)
    claims = [("неподтверждённое", False), ("без поля", None)] + [
        (f"утверждение {i}", True) for i in range(VIEW_MAX_CLAIMS + 2)
    ]
    _post(db, channel, claims=claims)

    posted = build_view_input(db, channel, NOW).data["posts"][0]

    assert posted["claims"] == [
        {"kind": "fact", "text": f"утверждение {i}", "origin": "own"}
        for i in range(VIEW_MAX_CLAIMS)
    ]


def test_input_post_limit_newest_first_and_left_posts(db):
    channel = _channel(db)
    posts = [_post(db, channel, hours_ago=1 + i) for i in range(VIEW_MAX_POSTS + 3)]

    view_input = build_view_input(db, channel, NOW)

    assert [p["post_id"] for p in view_input.data["posts"]] == [
        p.id for p in posts[:VIEW_MAX_POSTS]
    ]
    assert view_input.left_posts == 3


def test_input_previous_from_latest_view_without_dropped(db):
    channel = _channel(db)
    other = _channel(db)
    _view(db, channel, [_thesis("старый")], created_at=NOW - timedelta(days=14))
    _view(
        db,
        channel,
        [_thesis("первый", "new"), _thesis("снятый", "dropped"), _thesis("второй", "changed")],
    )
    _view(db, other, [_thesis("чужой")], created_at=NOW - timedelta(days=1))

    previous = build_view_input(db, channel, NOW).data["previous"]

    assert previous == [{"id": 1, "text": "первый"}, {"id": 2, "text": "второй"}]


def test_input_previous_limited_to_ten(db):
    channel = _channel(db)
    _view(db, channel, [_thesis(f"т{i}") for i in range(12)])
    previous = build_view_input(db, channel, NOW).data["previous"]
    assert [p["id"] for p in previous] == list(range(1, 11))


def _input(post_ids=(11, 12), previous=("прежний 1", "прежний 2"), left=0) -> ViewInput:
    return ViewInput(
        {
            "channel": {"title": "К", "role_main": None},
            "period": {"from": "a", "to": "b"},
            "posts": [
                {"post_id": pid, "date": "d", "summary": "s", "claims": []} for pid in post_ids
            ],
            "previous": [{"id": i, "text": t} for i, t in enumerate(previous, 1)],
        },
        left,
    )


def test_parse_full_answer():
    answer = {
        "summary": "  Итог недели  ",
        "theses": [
            {"text": "Новый", "post_ids": [11], "status": "new", "prev_id": 2},
            {"text": "Тот же", "post_ids": [12, 11], "status": "same", "prev_id": 1},
            {"text": "Снят", "post_ids": [], "status": "dropped", "prev_id": 2},
        ],
        "forecasts": [{"text": "Будет так", "post_ids": [12]}],
        "tone": "тревожный",
    }

    content = parse_view(answer, _input(left=4))

    assert content == {
        "summary": "Итог недели",
        "theses": [
            {"text": "Новый", "post_ids": [11], "status": "new", "prev_text": None},
            {"text": "Тот же", "post_ids": [12, 11], "status": "same", "prev_text": "прежний 1"},
            {"text": "Снят", "post_ids": [], "status": "dropped", "prev_text": "прежний 2"},
        ],
        "forecasts": [{"text": "Будет так", "post_ids": [12]}],
        "tone": "тревожный",
        "input_posts": 2,
        "left_posts": 4,
    }


def test_parse_post_ids_checked_against_input(caplog):
    answer = {
        "summary": "s",
        "theses": [
            {"text": "Чужие и bool", "post_ids": [99, True, 11, 11, "12"], "status": "new"},
            {"text": "Только чужие", "post_ids": [99, True], "status": "new"},
        ],
        "forecasts": [
            {"text": "Чужой", "post_ids": [99]},
            {"text": "Повтор", "post_ids": [12, 12]},
            {"text": "Не список", "post_ids": 12},
        ],
    }

    with caplog.at_level(logging.WARNING, logger="core.profile.view"):
        content = parse_view(answer, _input())

    assert content["theses"] == [
        {"text": "Чужие и bool", "post_ids": [11], "status": "new", "prev_text": None}
    ]
    assert content["forecasts"] == [{"text": "Повтор", "post_ids": [12]}]
    assert "foreign post_id 99" in caplog.text


def test_parse_drops_bad_theses(caplog):
    answer = {
        "summary": "s",
        "theses": [
            {"text": "  ", "post_ids": [11], "status": "new"},
            {"text": "Чужой статус", "post_ids": [11], "status": "maybe"},
            {"text": "Без prev_id", "post_ids": [11], "status": "same"},
            {"text": "Чужой prev_id", "post_ids": [11], "status": "changed", "prev_id": 3},
            {"text": "bool prev_id", "post_ids": [11], "status": "same", "prev_id": True},
            {"text": "Первый", "post_ids": [11], "status": "same", "prev_id": 1},
            {"text": "Повтор prev_id", "post_ids": [12], "status": "changed", "prev_id": 1},
            {"text": "Снят без prev_id", "post_ids": [], "status": "dropped"},
            "не объект",
        ],
    }

    with caplog.at_level(logging.WARNING, logger="core.profile.view"):
        content = parse_view(answer, _input())

    assert [t["text"] for t in content["theses"]] == ["Первый"]
    assert content["forecasts"] == []
    assert content["tone"] == ""
    assert "repeated prev_id 1" in caplog.text


def test_parse_limits_and_clips():
    answer = {
        "summary": "с" * 2000,
        "theses": [
            {"text": "т" * 600, "post_ids": [11], "status": "new"}
            for _ in range(VIEW_MAX_THESES + 2)
        ],
        "forecasts": [{"text": f"п{i}", "post_ids": [11]} for i in range(12)],
        "tone": "т" * 300,
    }

    content = parse_view(answer, _input())

    assert len(content["summary"]) == 1000
    assert len(content["theses"]) == VIEW_MAX_THESES
    assert len(content["theses"][0]["text"]) == TEXT_MAX
    assert len(content["forecasts"]) == 10
    assert len(content["tone"]) == 200


@pytest.mark.parametrize(
    "answer",
    [[], "текст", None, {"theses": []}, {"summary": "   "}, {"summary": 5}],
)
def test_parse_not_object_or_empty_summary_raises(answer):
    with pytest.raises(ViewSchemaError):
        parse_view(answer, _input())


class FakeLLM:
    """Returns scripted answers (dict, or an exception to raise) one per call."""

    def __init__(self, *script, cost=0.002):
        self.script = list(script)
        self.cost = cost
        self.calls: list[dict] = []

    def __call__(self, session, **kwargs):
        self.calls.append(kwargs)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return LLMResult(text="", data=item, cost_usd=self.cost, model="fake-view")


VIEW_PROMPT = "ПРОМПТ ВЗГЛЯДА АВТОРА JSON"


@pytest.fixture
def prompt(db) -> Prompt:
    active = db.scalar(select(Prompt).where(Prompt.kind == "channel_view", Prompt.is_active))
    if active is None:
        active = Prompt(kind="channel_view", version=9001, text=VIEW_PROMPT, is_active=True)
        db.add(active)
        db.flush()
    return active


def _answer(post_id, status="new", prev_id=None, text="Тезис"):
    thesis = {"text": text, "post_ids": [post_id], "status": status}
    if prev_id is not None:
        thesis["prev_id"] = prev_id
    return {
        "summary": "Итог недели",
        "theses": [thesis],
        "forecasts": [{"text": "Прогноз", "post_ids": [post_id]}],
        "tone": "спокойный",
    }


def _views(db, channel) -> list[ChannelView]:
    return list(
        db.scalars(
            select(ChannelView).where(ChannelView.channel_id == channel.id).order_by(ChannelView.id)
        )
    )


def test_build_view_saves_row(db, prompt):
    channel = _channel(db)
    post = _post(db, channel)
    llm = FakeLLM(_answer(post.id))

    row = build_view(db, channel, llm, NOW, "backfill")

    digest = hashlib.sha256(prompt.text.encode("utf-8")).hexdigest()
    assert row.snapshot_hash == digest
    snapshot = db.get(PromptSnapshot, digest)
    assert snapshot.text == prompt.text and snapshot.prompt_id == prompt.id
    assert row.model == "fake-view"
    assert row.cost_usd == pytest.approx(0.002)
    assert row.period_from == NOW - timedelta(days=7) and row.period_to == NOW
    assert row.created_at == NOW
    assert row.content == {
        "summary": "Итог недели",
        "theses": [{"text": "Тезис", "post_ids": [post.id], "status": "new", "prev_text": None}],
        "forecasts": [{"text": "Прогноз", "post_ids": [post.id]}],
        "tone": "спокойный",
        "input_posts": 1,
        "left_posts": 0,
    }
    assert _views(db, channel) == [row]
    (call,) = llm.calls
    assert call["purpose"] == "channel_view" and call["priority"] == "backfill"
    assert call["system"] == prompt.text and call["items"] == 1
    assert json.loads(call["user"])["posts"][0]["post_id"] == post.id


def test_build_view_twice_keeps_history(db, prompt):
    channel = _channel(db)
    post = _post(db, channel)
    llm = FakeLLM(_answer(post.id), _answer(post.id, "same", prev_id=1, text="Тот же"))

    first = build_view(db, channel, llm, NOW, "daily")
    second = build_view(db, channel, llm, NOW + timedelta(hours=1), "daily")

    assert _views(db, channel) == [first, second]
    assert json.loads(llm.calls[1]["user"])["previous"] == [{"id": 1, "text": "Тезис"}]
    assert second.content["theses"][0]["prev_text"] == "Тезис"


def test_build_view_without_input_makes_no_call(db, prompt):
    channel = _channel(db)
    _post(db, channel, hours_ago=24 * 8)
    llm = FakeLLM()

    assert build_view(db, channel, llm, NOW, "daily") is None
    assert llm.calls == []
    assert _views(db, channel) == []


def test_build_view_retries_bad_answer_and_sums_cost(db, prompt):
    channel = _channel(db)
    post = _post(db, channel)
    llm = FakeLLM({"summary": " "}, _answer(post.id))

    row = build_view(db, channel, llm, NOW, "daily")

    assert len(llm.calls) == 2
    assert row.cost_usd == pytest.approx(0.004)
    assert _views(db, channel) == [row]


@pytest.mark.parametrize(
    "script, error",
    [
        ((LLMBadResponse("не JSON"), LLMBadResponse("не JSON")), LLMBadResponse),
        ((["список"], {"theses": []}), ViewSchemaError),
    ],
)
def test_build_view_two_bad_answers_raise_and_save_nothing(db, prompt, script, error):
    channel = _channel(db)
    _post(db, channel)
    snapshots = db.scalar(select(func.count()).select_from(PromptSnapshot))
    llm = FakeLLM(*script)

    with pytest.raises(error):
        build_view(db, channel, llm, NOW, "daily")

    assert len(llm.calls) == 2
    assert _views(db, channel) == []
    assert db.scalar(select(func.count()).select_from(PromptSnapshot)) == snapshots


@pytest.mark.parametrize(
    "error",
    [LLMRejected("Запрос отклонён провайдером «X» (HTTP 400): risk"), BudgetExceeded("лимит")],
)
def test_build_view_rejected_or_gateway_error_not_retried(db, prompt, error):
    channel = _channel(db)
    _post(db, channel)
    llm = FakeLLM(error)

    with pytest.raises(type(error)):
        build_view(db, channel, llm, NOW, "daily")

    assert len(llm.calls) == 1
    assert _views(db, channel) == []


# --- schedule and worker step ------------------------------------------------------------------

TBILISI = ZoneInfo("Asia/Tbilisi")
# NOW is Monday 10:00 in Tbilisi (UTC+4): the default slot is Monday 06:00 local = 02:00 UTC.
SLOT = datetime(2026, 11, 23, 2, 0, tzinfo=UTC)
PREVIOUS_SLOT = SLOT - timedelta(days=7)
# Monday 08:00 local a week later: the next slot, the posts made an hour before NOW still fit.
NEXT_WEEK = NOW + timedelta(days=7) - timedelta(hours=2)
REJECTED = "Запрос отклонён провайдером «X» (HTTP 400): risk"


@pytest.mark.parametrize(
    "now, expected",
    [
        (datetime(2026, 11, 22, 18, 0, tzinfo=UTC), PREVIOUS_SLOT),  # Sunday 22:00 local
        (datetime(2026, 11, 23, 1, 59, tzinfo=UTC), PREVIOUS_SLOT),  # Monday 05:59 local
        (datetime(2026, 11, 23, 2, 0, tzinfo=UTC), SLOT),  # Monday 06:00 local
        (datetime(2026, 11, 29, 19, 0, tzinfo=UTC), SLOT),  # Sunday 23:00 local
    ],
)
def test_due_week_slot_default_monday_morning(now, expected):
    assert due_week_slot(now, DEFAULT_SCHEDULE, TBILISI) == expected


def test_due_week_slot_uses_local_date_and_weekday():
    # Sunday 21:00 UTC is already Monday 01:00 in Tbilisi.
    schedule = {"weekday": 1, "time": "00:30"}
    now = datetime(2026, 11, 22, 21, 0, tzinfo=UTC)
    assert due_week_slot(now, schedule, TBILISI) == datetime(2026, 11, 22, 20, 30, tzinfo=UTC)
    # Friday 19:00 local.
    friday = {"weekday": 5, "time": "19:00"}
    assert due_week_slot(NOW, friday, TBILISI) == datetime(2026, 11, 20, 15, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "schedule",
    [
        None,
        [],
        "06:00",
        {"weekday": 0, "time": "06:00"},
        {"weekday": 8, "time": "06:00"},
        {"weekday": True, "time": "06:00"},
        {"weekday": "5", "time": "06:00"},
        {"weekday": 5, "time": "25:00"},
        {"weekday": 5},
    ],
)
def test_due_week_slot_junk_schedule_is_default(schedule):
    assert due_week_slot(NOW, schedule, TBILISI) == SLOT


def test_view_schedule_reads_setting_and_defaults(db):
    db.execute(delete(Setting).where(Setting.key == "channel_view_schedule"))
    assert view_schedule(db) == DEFAULT_SCHEDULE
    set_setting(db, "channel_view_schedule", {"weekday": 7, "time": " 21:15 "})
    assert view_schedule(db) == {"weekday": 7, "time": "21:15"}
    set_setting(db, "channel_view_schedule", {"weekday": 9, "time": "21:15"})
    assert view_schedule(db) == DEFAULT_SCHEDULE


@pytest.fixture
def on(db, prompt, monkeypatch):
    """The step switched on, default schedule, `APP_TZ` Asia/Tbilisi."""
    monkeypatch.setattr(view, "get_settings", lambda: SimpleNamespace(app_tz="Asia/Tbilisi"))
    set_setting(db, "channel_view_enabled", True)
    keys = ["channel_view_schedule", "channel_view_attempts"]
    db.execute(delete(Setting).where(Setting.key.in_(keys)))
    db.flush()
    return db


def _record(db):
    return get_setting(db, "channel_view_attempts")


@pytest.mark.parametrize("value", ["missing", False, "yes", 1])
def test_step_disabled_returns_zero_without_reads(db, prompt, value):
    if value == "missing":
        db.execute(delete(Setting).where(Setting.key == "channel_view_enabled"))
    else:
        set_setting(db, "channel_view_enabled", value)
    channel = _channel(db)
    _post(db, channel)
    db.flush()
    llm = FakeLLM()
    statements = []

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    engine = db.get_bind().engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        assert channel_view_step(db, llm, now=NOW) == 0
    finally:
        event.remove(engine, "before_cursor_execute", count)

    assert len(statements) == 1 and "settings" in statements[0]
    assert llm.calls == []
    assert _views(db, channel) == []


def test_step_builds_view_once_per_slot(on):
    db = on
    channel = _channel(db)
    post = _post(db, channel)
    llm = FakeLLM(_answer(post.id))

    assert channel_view_step(db, llm, now=NOW) == 1

    (row,) = _views(db, channel)
    assert row.created_at == NOW
    assert llm.calls[0]["priority"] == "backfill"
    assert channel_view_step(db, llm, now=NOW + timedelta(hours=1)) == 0
    assert len(llm.calls) == 1


def test_step_skips_channel_with_view_since_slot(on):
    db = on
    covered = _channel(db)
    _post(db, covered)
    _view(db, covered, [], created_at=SLOT)
    stale = _channel(db)
    post = _post(db, stale)
    _view(db, stale, [], created_at=SLOT - timedelta(seconds=1))
    llm = FakeLLM(_answer(post.id))

    assert channel_view_step(db, llm, now=NOW) == 1

    assert len(_views(db, covered)) == 1
    assert len(_views(db, stale)) == 2
    assert channel_view_step(db, llm, now=NOW) == 0
    assert len(llm.calls) == 1


def test_step_skips_idle_channels_and_channels_without_posts(on):
    db = on
    for status in ("paused", "archived", "rejected"):
        idle = _channel(db)
        idle.status = status
        _post(db, idle)
    old = _channel(db)
    _post(db, old, hours_ago=24 * 8)
    _channel(db)
    skipped = _channel(db)
    _post(db, skipped, skip=True)
    db.flush()
    llm = FakeLLM()

    assert channel_view_step(db, llm, now=NOW) == 0
    assert llm.calls == []
    assert _record(db) is None


def test_step_one_channel_per_tick_in_id_order(on):
    db = on
    first, second = _channel(db), _channel(db)
    p1, p2 = _post(db, first), _post(db, second)
    llm = FakeLLM(_answer(p1.id), _answer(p2.id))

    assert channel_view_step(db, llm, now=NOW) == 1
    assert len(_views(db, first)) == 1 and _views(db, second) == []
    assert channel_view_step(db, llm, now=NOW) == 1
    assert len(_views(db, second)) == 1
    assert len(llm.calls) == 2


@pytest.mark.parametrize(
    "script, calls, text",
    [
        ((LLMRejected(REJECTED),), 1, "HTTP 400"),
        ((LLMBadResponse("не JSON"), LLMBadResponse("не JSON")), 2, "не JSON"),
        (({}, {}), 2, "summary"),
    ],
)
def test_step_failure_is_recorded_not_raised(on, script, calls, text):
    db = on
    channel = _channel(db)
    _post(db, channel)
    llm = FakeLLM(*script)

    assert channel_view_step(db, llm, now=NOW) == 0

    assert len(llm.calls) == calls
    record = _record(db)
    assert record["slot"] == SLOT.isoformat()
    entry = record["channels"][str(channel.id)]
    assert entry["count"] == 1 and entry["last_at"] == NOW.isoformat()
    assert text in entry["error"] and len(entry["error"]) <= 500
    assert _views(db, channel) == []


def test_step_two_attempts_with_pause_then_new_slot_from_zero(on):
    db = on
    channel = _channel(db)
    post = _post(db, channel)
    llm = FakeLLM(LLMRejected(REJECTED), LLMRejected(REJECTED), LLMRejected(REJECTED))
    key = str(channel.id)

    assert channel_view_step(db, llm, now=NOW) == 0
    # Within the pause: no call.
    assert channel_view_step(db, llm, now=NOW + VIEW_RETRY_PAUSE - timedelta(seconds=1)) == 0
    assert len(llm.calls) == 1
    assert channel_view_step(db, llm, now=NOW + VIEW_RETRY_PAUSE) == 0
    assert len(llm.calls) == 2
    assert _record(db)["channels"][key]["count"] == 2
    # Attempts used up: the channel is left alone for the rest of the slot.
    assert channel_view_step(db, llm, now=NOW + timedelta(days=3)) == 0
    assert len(llm.calls) == 2

    # The next weekly slot starts from zero.
    assert channel_view_step(db, llm, now=NEXT_WEEK) == 0
    assert len(llm.calls) == 3
    record = _record(db)
    assert record["slot"] == (SLOT + timedelta(days=7)).isoformat()
    assert list(record["channels"]) == [key] and record["channels"][key]["count"] == 1
    llm.script.append(_answer(post.id))
    assert channel_view_step(db, llm, now=NEXT_WEEK + VIEW_RETRY_PAUSE) == 1


def test_step_failed_channel_does_not_block_the_next(on):
    db = on
    failing, other = _channel(db), _channel(db)
    _post(db, failing)
    post = _post(db, other)
    llm = FakeLLM(LLMRejected("отказ"), _answer(post.id))

    assert channel_view_step(db, llm, now=NOW) == 0
    assert channel_view_step(db, llm, now=NOW + timedelta(minutes=1)) == 1

    assert _views(db, failing) == [] and len(_views(db, other)) == 1
    assert list(_record(db)["channels"]) == [str(failing.id)]


def test_step_success_after_failure_removes_entry(on):
    db = on
    channel = _channel(db)
    post = _post(db, channel)
    llm = FakeLLM(LLMRejected("отказ"), _answer(post.id))

    assert channel_view_step(db, llm, now=NOW) == 0
    assert channel_view_step(db, llm, now=NOW + VIEW_RETRY_PAUSE) == 1

    assert _record(db) == {"slot": SLOT.isoformat(), "channels": {}}


@pytest.mark.parametrize(
    "error",
    [BudgetExceeded("лимит"), PeakHoursDeferred("пик"), LLMAuthError("ключ"), LLMError("сеть")],
)
def test_step_gateway_errors_propagate_and_are_not_counted(on, error):
    db = on
    channel = _channel(db)
    _post(db, channel)
    llm = FakeLLM(error)

    with pytest.raises(type(error)):
        channel_view_step(db, llm, now=NOW)

    assert _record(db) is None
    assert _views(db, channel) == []
