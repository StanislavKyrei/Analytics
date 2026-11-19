import json
import logging
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, func, select

from core.db.models import (
    Channel,
    Digest,
    Extraction,
    Post,
    Prompt,
    PromptSnapshot,
    Setting,
    Story,
    Thesis,
    ThesisClaim,
)
from core.db.settings import set_setting
from core.digest.theses import (
    THESES_MAX_CLAIMS,
    THESES_MAX_STORIES,
    ClaimRef,
    ParsedStory,
    ParsedThesis,
    ThesesSchemaError,
    build_theses_input,
    parse_theses,
    save_theses,
    theses_step,
)
from core.llm_gateway import BudgetExceeded, LLMAuthError, LLMBadResponse, LLMRejected, LLMResult

NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
_counter = {"n": 0}


class FakeLLM:
    """`script` items are used in turn: an answer dict, an exception or None (a valid empty one)."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls: list[dict] = []

    def __call__(self, session, **kwargs):
        self.calls.append(kwargs)
        item = self.script.pop(0) if self.script else {"stories": []}
        if isinstance(item, Exception):
            raise item
        return LLMResult(text="", data=item, cost_usd=0.01, model="fake")


def _bad(*_):
    return LLMBadResponse("не JSON")


def _channel(db, side_code=None) -> Channel:
    _counter["n"] += 1
    channel = Channel(
        status="active",
        username=f"thch{_counter['n']}",
        title=f"К{_counter['n']}",
        side_code=side_code,
    )
    db.add(channel)
    db.flush()
    return channel


def _post(db, channel, claims, hours_ago=1) -> Post:
    """A post with a current extraction; `claims` — list of (claim id, text, quote_ok)."""
    _counter["n"] += 1
    when = NOW - timedelta(hours=hours_ago)
    post = Post(
        channel_id=channel.id,
        tg_msg_id=_counter["n"],
        text="text",
        date=when,
        created_at=when,
        status="done",
    )
    db.add(post)
    db.flush()
    if db.get(PromptSnapshot, "theses-test") is None:
        db.add(PromptSnapshot(hash="theses-test", text="p"))
        db.flush()
    db.add(
        Extraction(
            post_id=post.id,
            snapshot_hash="theses-test",
            model="m",
            data={
                "summary": "Итог",
                "claims": [
                    {"id": cid, "kind": "fact", "text": text, "quote_ok": ok}
                    for cid, text, ok in claims
                ],
            },
            is_current=True,
        )
    )
    db.flush()
    return post


def _prompt(db) -> None:
    if db.scalar(select(Prompt).where(Prompt.kind == "theses", Prompt.is_active)) is None:
        db.add(Prompt(kind="theses", version=9001, text="ПРОМПТ ТЕЗИСОВ JSON", is_active=True))
        db.flush()


def _story(db, key="oil", title="Нефть") -> Story:
    row = Story(key=key, title=title, first_seen_at=NOW, last_seen_at=NOW)
    db.add(row)
    db.flush()
    return row


def _digest(db, stories, created_at=NOW) -> Digest:
    """`stories`: list of (Story, [(channel, [posts])]) -> a digest with `story_id` in content."""
    content = {
        "stories": [
            {
                "key": story.key,
                "title": story.title,
                "story_id": story.id,
                "positions": [
                    {"channel_id": ch.id, "post_ids": [p.id for p in posts], "text": "т"}
                    for ch, posts in positions
                ],
            }
            for story, positions in stories
        ]
    }
    row = Digest(
        created_at=created_at,
        period_from=created_at - timedelta(hours=12),
        period_to=created_at,
        content=content,
    )
    db.add(row)
    db.flush()
    return row


@pytest.fixture
def world(db):
    """Two channels (sides `a`, `b`), one story with a post in each, a digest, step enabled."""
    set_setting(db, "theses_enabled", True)
    _prompt(db)
    ch_a, ch_b = _channel(db, "a"), _channel(db, "b")
    p_a = _post(db, ch_a, [("1", "Квоты соблюдаются", True), ("2", "Цена вырастет", True)])
    p_b = _post(db, ch_b, [("1", "Квоты нарушаются", True), ("2", "не подтверждено", False)])
    story = _story(db)
    digest = _digest(db, [(story, [(ch_a, [p_a]), (ch_b, [p_b])])])
    return {"ch_a": ch_a, "ch_b": ch_b, "p_a": p_a, "p_b": p_b, "story": story, "digest": digest}


def _answer(w, theses):
    return {"stories": [{"story_id": w["story"].id, "theses": theses}]}


def _good(w, thesis_id=None, text="Квоты будут соблюдаться"):
    return _answer(
        w,
        [
            {
                "thesis_id": thesis_id,
                "text": text,
                "support": [f"{w['p_a'].id}:1"],
                "oppose": [f"{w['p_b'].id}:1"],
            }
        ],
    )


def _count(db, model):
    return db.scalar(select(func.count()).select_from(model))


# --- switch and selection ----------------------------------------------------------------------


@pytest.mark.parametrize("value", ["missing", False, "yes", 1])
def test_disabled_step_makes_no_call_and_no_record(db, world, value):
    if value == "missing":
        db.execute(delete(Setting).where(Setting.key == "theses_enabled"))
    else:
        set_setting(db, "theses_enabled", value)
    llm = FakeLLM(_good(world))

    assert theses_step(db, llm, now=NOW) == 0

    assert llm.calls == []
    assert _count(db, Thesis) == 0 and _count(db, ThesisClaim) == 0
    db.refresh(world["digest"])
    assert world["digest"].theses_at is None and world["digest"].theses_attempts == 0


def test_step_saves_theses_and_closes_the_digest(db, world):
    llm = FakeLLM(_good(world))

    assert theses_step(db, llm, now=NOW) == 1

    assert len(llm.calls) == 1
    call = llm.calls[0]
    assert call["purpose"] == "theses" and call["priority"] == "daily"
    assert call["system"] == "ПРОМПТ ТЕЗИСОВ JSON"
    sent = json.loads(call["user"])
    assert [s["story_id"] for s in sent["stories"]] == [world["story"].id]
    thesis = db.scalars(select(Thesis)).one()
    assert thesis.story_id == world["story"].id and thesis.text == "Квоты будут соблюдаться"
    links = db.scalars(select(ThesisClaim).order_by(ThesisClaim.stance)).all()
    assert [(c.post_id, c.claim_local_id, c.stance) for c in links] == [
        (world["p_b"].id, "1", "oppose"),
        (world["p_a"].id, "1", "support"),
    ]
    assert {c.channel_id for c in links} == {world["ch_a"].id, world["ch_b"].id}
    assert {c.digest_id for c in links} == {world["digest"].id}
    db.refresh(world["digest"])
    assert world["digest"].theses_at == NOW and world["digest"].theses_error is None
    # Closed: the next tick does not call the model.
    assert theses_step(db, llm, now=NOW + timedelta(minutes=1)) == 0
    assert len(llm.calls) == 1


def test_story_of_one_channel_is_not_sent_and_digest_is_closed(db):
    set_setting(db, "theses_enabled", True)
    _prompt(db)
    ch = _channel(db)
    post = _post(db, ch, [("1", "Текст", True)])
    digest = _digest(db, [(_story(db), [(ch, [post])])])
    llm = FakeLLM()

    assert theses_step(db, llm, now=NOW) == 0

    assert llm.calls == []
    db.refresh(digest)
    assert digest.theses_at == NOW and digest.theses_attempts == 0


def test_only_two_channel_stories_go_to_the_model(db, world):
    ch = _channel(db)
    post = _post(db, ch, [("1", "Текст", True)])
    lone = _story(db, "lone", "Одинокий")
    content = dict(world["digest"].content)
    content["stories"] = [
        *content["stories"],
        {
            "key": "lone",
            "title": "Одинокий",
            "story_id": lone.id,
            "positions": [{"channel_id": ch.id, "post_ids": [post.id], "text": "т"}],
        },
        {"key": "old", "title": "Без story_id", "positions": []},
    ]
    world["digest"].content = content
    db.flush()

    data = build_theses_input(db, world["digest"])

    assert [s["story_id"] for s in data["stories"]] == [world["story"].id]


def test_input_shape_claims_and_existing_theses(db, world):
    p_a, p_b = world["p_a"], world["p_b"]
    story = world["story"]
    db.add_all([Thesis(story_id=story.id, text=f"Тезис {i}") for i in range(12)])
    db.flush()
    ids = db.scalars(select(Thesis.id).order_by(Thesis.id)).all()

    data = build_theses_input(db, world["digest"])

    (item,) = data["stories"]
    assert item["title"] == "Нефть"
    # Only claims with a confirmed quote; the newest post first (p_b is 1 h old as p_a: by id).
    assert sorted(c["ref"] for c in item["claims"]) == sorted(
        [f"{p_a.id}:1", f"{p_a.id}:2", f"{p_b.id}:1"]
    )
    claim = next(c for c in item["claims"] if c["ref"] == f"{p_a.id}:1")
    assert claim == {
        "ref": f"{p_a.id}:1",
        "channel_id": world["ch_a"].id,
        "side_code": "a",
        "kind": "fact",
        "text": "Квоты соблюдаются",
    }
    assert len(item["theses"]) == 10
    assert {t["thesis_id"] for t in item["theses"]} == set(ids[-10:])


@pytest.mark.parametrize("status", ["paused", "archived", "rejected"])
def test_claims_of_idle_channels_do_not_go_to_theses(db, world, status):
    ch_c = _channel(db, "c")
    p_c = _post(db, ch_c, [("1", "Квоты отменят", True)])
    content = dict(world["digest"].content)
    story = dict(content["stories"][0])
    story["positions"] = [
        *story["positions"],
        {"channel_id": ch_c.id, "post_ids": [p_c.id], "text": "т"},
    ]
    content["stories"] = [story]
    world["digest"].content = content
    ch_c.status = status
    db.flush()

    (item,) = build_theses_input(db, world["digest"])["stories"]

    assert {c["channel_id"] for c in item["claims"]} == {world["ch_a"].id, world["ch_b"].id}

    # With one of the two remaining channels idle too, the story has claims of one channel.
    world["ch_b"].status = status
    db.flush()
    assert build_theses_input(db, world["digest"])["stories"] == []


def test_input_limits_claims_per_story_and_stories_per_digest(db):
    ch_a, ch_b = _channel(db), _channel(db)
    many = [(str(i), f"Утверждение {i}", True) for i in range(THESES_MAX_CLAIMS + 10)]
    p_a, p_b = _post(db, ch_a, many), _post(db, ch_b, [("1", "Другое", True)])
    stories = [
        (_story(db, f"s{i}", f"Сюжет {i}"), [(ch_a, [p_a]), (ch_b, [p_b])])
        for i in range(THESES_MAX_STORIES + 3)
    ]
    digest = _digest(db, stories)

    data = build_theses_input(db, digest)

    assert len(data["stories"]) == THESES_MAX_STORIES
    assert all(len(s["claims"]) == THESES_MAX_CLAIMS for s in data["stories"])
    assert [s["title"] for s in data["stories"]] == [f"Сюжет {i}" for i in range(10)]


def test_digest_older_than_48_hours_is_not_taken(db, world):
    old = _digest(db, [], created_at=NOW - timedelta(hours=49))
    world["digest"].created_at = NOW - timedelta(hours=49)
    db.flush()
    llm = FakeLLM(_good(world))

    assert theses_step(db, llm, now=NOW) == 0

    assert llm.calls == [] and _count(db, Thesis) == 0
    db.refresh(old)
    assert old.theses_at is None


def test_only_the_newest_digest_is_taken(db, world):
    newer = _digest(db, [], created_at=NOW + timedelta(hours=1))
    llm = FakeLLM(_good(world))

    # The newest digest has no stories: it is closed without a call; the older one is left.
    assert theses_step(db, llm, now=NOW + timedelta(hours=2)) == 0

    assert llm.calls == []
    db.refresh(newer)
    db.refresh(world["digest"])
    assert newer.theses_at is not None and world["digest"].theses_at is None


# --- parse_theses ------------------------------------------------------------------------------


def _input(db, world):
    return build_theses_input(db, world["digest"])


def test_parse_drops_foreign_ids_refs_and_one_channel_theses(db, world, caplog):
    p_a, p_b = world["p_a"], world["p_b"]
    own = Thesis(story_id=world["story"].id, text="Свой")
    other_story = _story(db, "other", "Другой")
    foreign = Thesis(story_id=other_story.id, text="Чужой")
    db.add_all([own, foreign])
    db.flush()
    data = {
        "stories": [
            {"story_id": 999999, "theses": [{"text": "x", "support": [], "oppose": []}]},
            {
                "story_id": world["story"].id,
                "theses": [
                    # foreign thesis_id -> a new thesis; foreign ref dropped, the rest stays
                    {
                        "thesis_id": foreign.id,
                        "text": "Новый",
                        "support": [f"{p_a.id}:1", "1:1", f"{p_a.id}:99"],
                        "oppose": [f"{p_b.id}:1"],
                    },
                    # one channel only
                    {
                        "thesis_id": None,
                        "text": "Один канал",
                        "support": [f"{p_a.id}:1", f"{p_a.id}:2"],
                    },
                    # unconfirmed quote claim is not in the input
                    {"text": "Без цитаты", "support": [f"{p_a.id}:1"], "oppose": [f"{p_b.id}:2"]},
                    # empty text
                    {"text": "  ", "support": [f"{p_a.id}:1"], "oppose": [f"{p_b.id}:1"]},
                    # a ref both in support and oppose is dropped from both
                    {
                        "thesis_id": own.id,
                        "text": "Двойной",
                        "support": [f"{p_a.id}:1", f"{p_a.id}:2"],
                        "oppose": [f"{p_a.id}:2", f"{p_b.id}:1"],
                    },
                    {
                        "thesis_id": own.id,
                        "text": "Повтор id",
                        "support": [f"{p_a.id}:1"],
                        "oppose": [f"{p_b.id}:1"],
                    },
                    "not a dict",
                ],
            },
        ]
    }
    # `own` is in the input only when it exists before the input is built.
    theses_input = _input(db, world)

    with caplog.at_level(logging.WARNING):
        parsed = parse_theses(data, theses_input)

    assert [p.story_id for p in parsed] == [world["story"].id]
    new, double = parsed[0].theses
    assert new.thesis_id is None and new.text == "Новый"
    assert new.support == [ClaimRef(p_a.id, "1", world["ch_a"].id)]
    assert new.oppose == [ClaimRef(p_b.id, "1", world["ch_b"].id)]
    assert double.thesis_id == own.id
    assert double.support == [ClaimRef(p_a.id, "1", world["ch_a"].id)]
    assert double.oppose == [ClaimRef(p_b.id, "1", world["ch_b"].id)]
    assert "foreign ref" in caplog.text and "not in the input" in caplog.text


def test_parse_keeps_at_most_five_theses_per_story(db, world):
    p_a, p_b = world["p_a"], world["p_b"]
    theses = [
        {"text": f"Тезис {i}", "support": [f"{p_a.id}:1"], "oppose": [f"{p_b.id}:1"]}
        for i in range(8)
    ]

    parsed = parse_theses(_answer(world, theses), _input(db, world))

    assert [t.text for t in parsed[0].theses] == [f"Тезис {i}" for i in range(5)]


@pytest.mark.parametrize("data", [None, [], "text", {"x": 1}, {"stories": "nope"}])
def test_parse_rejects_a_wrong_shape(db, world, data):
    with pytest.raises(ThesesSchemaError):
        parse_theses(data, _input(db, world))


# --- save_theses -------------------------------------------------------------------------------


def test_repeat_of_the_same_digest_creates_no_duplicate_links(db, world):
    p_a, p_b = world["p_a"], world["p_b"]
    ref_a = ClaimRef(p_a.id, "1", world["ch_a"].id)
    ref_b = ClaimRef(p_b.id, "1", world["ch_b"].id)
    parsed = [ParsedStory(world["story"].id, [ParsedThesis(None, "Тезис", [ref_a], [ref_b])])]

    assert save_theses(db, world["digest"], parsed, NOW) == 1
    # The same answer again, with and without the id: the thesis and its links are reused.
    thesis = db.scalars(select(Thesis)).one()
    again = [ParsedStory(world["story"].id, [ParsedThesis(thesis.id, "Тезис", [ref_a], [ref_b])])]
    save_theses(db, world["digest"], again, NOW + timedelta(hours=1))
    save_theses(db, world["digest"], parsed, NOW + timedelta(hours=2))

    assert _count(db, Thesis) == 1
    assert _count(db, ThesisClaim) == 2
    db.refresh(thesis)
    assert thesis.updated_at == NOW + timedelta(hours=2)


def test_upsert_updates_stance_and_digest_of_a_link(db, world):
    p_a, p_b = world["p_a"], world["p_b"]
    ref_a = ClaimRef(p_a.id, "1", world["ch_a"].id)
    ref_b = ClaimRef(p_b.id, "1", world["ch_b"].id)
    first = [ParsedStory(world["story"].id, [ParsedThesis(None, "Тезис", [ref_a], [ref_b])])]
    save_theses(db, world["digest"], first, NOW)
    thesis = db.scalars(select(Thesis)).one()
    newer = _digest(db, [], created_at=NOW + timedelta(hours=12))

    # The next digest: channel b now supports, channel a opposes.
    second = [
        ParsedStory(world["story"].id, [ParsedThesis(thesis.id, "Тезис 2", [ref_b], [ref_a])])
    ]
    save_theses(db, newer, second, NOW + timedelta(hours=12))

    links = {(c.post_id): (c.stance, c.digest_id) for c in db.scalars(select(ThesisClaim))}
    assert links == {p_a.id: ("oppose", newer.id), p_b.id: ("support", newer.id)}
    db.refresh(thesis)
    assert thesis.text == "Тезис 2"


# --- failures and attempts ---------------------------------------------------------------------


def test_two_unusable_answers_count_attempts_and_stop_paid_calls(db, world):
    llm = FakeLLM(_bad(), _bad(), {"no": "stories"}, _bad(), _good(world))

    # Run 1: two unusable answers (one retry), one attempt counted.
    assert theses_step(db, llm, now=NOW) == 0
    assert len(llm.calls) == 2
    db.refresh(world["digest"])
    assert world["digest"].theses_attempts == 1 and world["digest"].theses_at is None
    assert "не JSON" in world["digest"].theses_error

    # Run 2: a schema error, then an unusable answer: the second attempt closes the digest.
    assert theses_step(db, llm, now=NOW + timedelta(minutes=1)) == 0
    assert len(llm.calls) == 4
    db.refresh(world["digest"])
    assert world["digest"].theses_attempts == 2 and world["digest"].theses_at == NOW + timedelta(
        minutes=1
    )

    # Later ticks do not call the model any more.
    assert theses_step(db, llm, now=NOW + timedelta(minutes=2)) == 0
    assert len(llm.calls) == 4
    assert _count(db, Thesis) == 0


def test_second_run_can_succeed_after_a_failed_one(db, world):
    llm = FakeLLM(_bad(), _bad(), _good(world))

    theses_step(db, llm, now=NOW)
    assert theses_step(db, llm, now=NOW + timedelta(minutes=1)) == 1

    db.refresh(world["digest"])
    assert world["digest"].theses_attempts == 1 and world["digest"].theses_error is None
    assert world["digest"].theses_at is not None
    assert _count(db, Thesis) == 1


def test_rejected_request_counts_an_attempt_without_retry(db, world):
    llm = FakeLLM(LLMRejected("Запрос отклонён (HTTP 400): x"))

    assert theses_step(db, llm, now=NOW) == 0

    assert len(llm.calls) == 1
    db.refresh(world["digest"])
    assert world["digest"].theses_attempts == 1
    assert "HTTP 400" in world["digest"].theses_error


@pytest.mark.parametrize("error", [BudgetExceeded("лимит"), LLMAuthError("ключ")])
def test_other_errors_propagate_nothing_written_and_not_counted(db, world, error):
    llm = FakeLLM(error)

    with pytest.raises(type(error)):
        theses_step(db, llm, now=NOW)

    db.refresh(world["digest"])
    assert world["digest"].theses_attempts == 0
    assert world["digest"].theses_at is None and world["digest"].theses_error is None
    assert _count(db, Thesis) == 0 and _count(db, ThesisClaim) == 0


def test_budget_error_after_an_unusable_answer_does_not_count_either(db, world):
    llm = FakeLLM(_bad(), BudgetExceeded("лимит"))

    with pytest.raises(BudgetExceeded):
        theses_step(db, llm, now=NOW)

    db.refresh(world["digest"])
    assert world["digest"].theses_attempts == 0 and world["digest"].theses_at is None


def test_step_reuses_a_thesis_when_the_model_returns_the_same_text_without_id(db, world):
    llm = FakeLLM(_good(world), _good(world))
    theses_step(db, llm, now=NOW)
    world["digest"].theses_at = None  # the same digest is processed again
    db.flush()

    assert theses_step(db, llm, now=NOW + timedelta(minutes=1)) == 1

    assert _count(db, Thesis) == 1 and _count(db, ThesisClaim) == 2
    # The second request already carried the existing thesis.
    assert json.loads(llm.calls[1]["user"])["stories"][0]["theses"][0]["text"] == (
        "Квоты будут соблюдаться"
    )
