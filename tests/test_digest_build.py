import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from core.db.models import Channel, Digest, Extraction, Post, Prompt, PromptSnapshot
from core.digest.build import (
    DigestFailed,
    DigestResponse,
    DigestSchemaError,
    build_digest,
    estimate_input_posts,
    parse_digest,
)
from core.llm_gateway import BudgetExceeded, LLMBadResponse, LLMResult, PeakHoursDeferred

NOW = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)
_counter = {"n": 0}


class FakeLLM:
    """Returns scripted answers (dict, or an exception to raise) one per call."""

    def __init__(self, *script, cost=0.01):
        self.script = list(script)
        self.cost = cost
        self.calls: list[dict] = []

    def __call__(self, session, **kwargs):
        self.calls.append(kwargs)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return LLMResult(text="", data=item, cost_usd=self.cost, model="fake")


def _prompt(db):
    if db.scalar(select(Prompt).where(Prompt.kind == "digest", Prompt.is_active)) is None:
        db.add(Prompt(kind="digest", version=9001, text="ПРОМПТ СВОДКИ", is_active=True))
        db.flush()


def _channel(db):
    _counter["n"] += 1
    channel = Channel(status="active", username=f"dch{_counter['n']}", title=f"К{_counter['n']}")
    db.add(channel)
    db.flush()
    return channel


def _post(db, channel, hours_ago, status="done"):
    """A post with a current extraction, published `hours_ago` hours before NOW."""
    _counter["n"] += 1
    post = Post(
        channel_id=channel.id,
        tg_msg_id=_counter["n"],
        date=NOW - timedelta(hours=hours_ago),
        text="text",
        status=status,
    )
    db.add(post)
    db.flush()
    if db.get(PromptSnapshot, "digest-build-test") is None:
        db.add(PromptSnapshot(hash="digest-build-test", text="p"))
        db.flush()
    db.add(
        Extraction(
            post_id=post.id,
            snapshot_hash="digest-build-test",
            model="m",
            data={"summary": "Итог", "claims": []},
            is_current=True,
        )
    )
    db.flush()
    return post


def _story(key, positions, **kwargs):
    story = {"key": key, "title": f"Заголовок {key}", "positions": positions}
    story.update(kwargs)
    return story


def _pos(channel, posts, text="текст"):
    return {"channel_id": channel.id, "post_ids": [p.id for p in posts], "text": text}


def test_empty_period_makes_no_call(db):
    _prompt(db)
    channel = _channel(db)
    _post(db, channel, hours_ago=30)  # before the default 24 h period
    _post(db, channel, hours_ago=2, status="new")  # not extracted
    llm = FakeLLM()

    assert build_digest(db, NOW, llm=llm) is None
    assert llm.calls == []
    assert db.scalar(select(Digest.id)) is None


def test_foreign_post_ids_and_empty_positions_dropped(db):
    _prompt(db)
    c1, c2 = _channel(db), _channel(db)
    p1, p2 = _post(db, c1, 3), _post(db, c2, 2)
    foreign = _post(db, c1, 40)  # outside of the period: not in the input
    answer = {
        "stories": [
            _story(
                "one",
                [
                    {"channel_id": c1.id, "post_ids": [p1.id, foreign.id, 999999], "text": "a"},
                    {"channel_id": c2.id, "post_ids": [foreign.id], "text": "only foreign"},
                    {"channel_id": 424242, "post_ids": [p2.id], "text": "foreign channel"},
                ],
                disagreement=None,
            ),
            _story("two", [{"channel_id": c2.id, "post_ids": [999998], "text": "none"}]),
            _story("three", []),
        ]
    }
    llm = FakeLLM(answer)

    digest = build_digest(db, NOW, llm=llm)

    stories = digest.content["stories"]
    assert [s["key"] for s in stories] == ["one"]
    assert stories[0]["positions"] == [{"channel_id": c1.id, "post_ids": [p1.id], "text": "a"}]
    assert digest.content["input_posts"] == 2
    assert digest.content["model"] == "fake"


def test_sorted_by_channels_then_freshness_then_key(db):
    _prompt(db)
    c1, c2, c3 = _channel(db), _channel(db), _channel(db)
    old1, old2 = _post(db, c1, 20), _post(db, c2, 19)
    mid = _post(db, c1, 10)
    fresh = _post(db, c3, 1)
    same_a, same_b = _post(db, c2, 5), _post(db, c2, 5)
    answer = {
        "stories": [
            _story("fresh-single", [_pos(c3, [fresh])]),
            _story("older-single", [_pos(c1, [mid])]),
            _story("two-channels", [_pos(c1, [old1]), _pos(c2, [old2])]),
            _story("b-same", [_pos(c2, [same_b])]),
            _story("a-same", [_pos(c2, [same_a])]),
        ]
    }

    digest = build_digest(db, NOW, llm=FakeLLM(answer))

    keys = [s["key"] for s in digest.content["stories"]]
    assert keys == ["two-channels", "fresh-single", "a-same", "b-same", "older-single"]


def test_call_arguments_and_saved_fields(db):
    _prompt(db)
    channel = _channel(db)
    post = _post(db, channel, 3)
    llm = FakeLLM({"stories": [_story("s", [_pos(channel, [post])])]}, cost=0.05)

    digest = build_digest(db, NOW, llm=llm)

    call = llm.calls[0]
    assert call["purpose"] == "digest"
    assert call["priority"] == "daily"
    assert call["system"] == "ПРОМПТ СВОДКИ"
    assert call["items"] == 1
    sent = json.loads(call["user"])
    assert [p["id"] for p in sent["posts"]] == [post.id]
    assert digest.id is not None
    assert digest.created_at == NOW
    assert digest.period_to == NOW
    assert digest.period_from == NOW - timedelta(hours=24)
    assert digest.cost_usd == pytest.approx(0.05)


def test_period_starts_at_previous_digest(db):
    _prompt(db)
    channel = _channel(db)
    last_to = NOW - timedelta(hours=6)
    db.add(
        Digest(
            created_at=NOW - timedelta(hours=12),
            period_from=NOW - timedelta(hours=40),
            period_to=NOW - timedelta(hours=12),
            content={"stories": []},
        )
    )
    db.add(
        Digest(
            created_at=last_to,
            period_from=NOW - timedelta(hours=12),
            period_to=last_to,
            content={"stories": [{"key": "old-story", "title": "Старый"}]},
        )
    )
    _post(db, channel, 8)  # before the previous digest: not in the period
    inside = _post(db, channel, 3)
    llm = FakeLLM({"stories": [_story("s", [_pos(channel, [inside])])]})

    assert estimate_input_posts(db, NOW) == 1
    digest = build_digest(db, NOW, llm=llm)

    assert digest.period_from == last_to
    sent = json.loads(llm.calls[0]["user"])
    assert [p["id"] for p in sent["posts"]] == [inside.id]
    assert sent["previous_stories"] == [{"key": "old-story", "title": "Старый"}]


def test_retry_after_bad_answer_sums_cost(db):
    _prompt(db)
    channel = _channel(db)
    post = _post(db, channel, 3)
    good = {"stories": [_story("s", [_pos(channel, [post])])]}
    llm = FakeLLM({"stories": "oops"}, good, cost=0.02)

    digest = build_digest(db, NOW, llm=llm)

    assert len(llm.calls) == 2
    assert digest.cost_usd == pytest.approx(0.04)
    assert [s["key"] for s in digest.content["stories"]] == ["s"]


def test_retry_after_bad_json(db):
    _prompt(db)
    channel = _channel(db)
    post = _post(db, channel, 3)
    good = {"stories": [_story("s", [_pos(channel, [post])])]}
    llm = FakeLLM(LLMBadResponse("не JSON"), good)

    digest = build_digest(db, NOW, llm=llm)

    assert len(llm.calls) == 2
    assert digest is not None


def test_two_bad_answers_fail_without_record(db):
    _prompt(db)
    channel = _channel(db)
    _post(db, channel, 3)
    llm = FakeLLM({"stories": "x"}, LLMBadResponse("не JSON"))

    with pytest.raises(DigestFailed):
        build_digest(db, NOW, llm=llm)

    assert len(llm.calls) == 2
    assert db.scalar(select(Digest.id)) is None


@pytest.mark.parametrize("error", [BudgetExceeded("b"), PeakHoursDeferred("p")])
def test_gateway_errors_propagate_without_retry(db, error):
    _prompt(db)
    channel = _channel(db)
    _post(db, channel, 3)
    llm = FakeLLM(error)

    with pytest.raises(type(error)):
        build_digest(db, NOW, llm=llm)

    assert len(llm.calls) == 1
    assert db.scalar(select(Digest.id)) is None


def test_all_stories_dropped_still_saves_empty_digest(db):
    _prompt(db)
    channel = _channel(db)
    _post(db, channel, 3)
    llm = FakeLLM({"stories": [_story("x", [{"channel_id": channel.id, "post_ids": [1234567]}])]})

    digest = build_digest(db, NOW, llm=llm)

    assert digest.content["stories"] == []
    assert build_digest(db, NOW, llm=FakeLLM()) is None  # period moved: nothing new


def test_parse_digest_accepts_optional_fields_missing_and_extras():
    parsed = parse_digest(
        {"stories": [{"key": "k", "title": "T", "positions": [], "extra": 1, "foo": "bar"}]}
    )

    assert isinstance(parsed, DigestResponse)
    story = parsed.stories[0]
    assert story.what_happened is None
    assert story.continues is None


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        {},
        {"stories": {}},
        {"stories": [{"title": "T", "positions": []}]},
        {"stories": [{"key": "k", "positions": []}]},
        {"stories": [{"key": "k", "title": "T"}]},
        {"stories": [{"key": "k", "title": "T", "positions": [{"post_ids": [1]}]}]},
        {"stories": [{"key": "k", "title": "T", "positions": [{"channel_id": "a"}]}]},
    ],
)
def test_parse_digest_rejects_bad_schema(data):
    with pytest.raises(DigestSchemaError) as info:
        parse_digest(data)

    assert str(info.value)


def test_estimate_input_posts_counts_period_without_llm(db):
    channel = _channel(db)
    _post(db, channel, 3)
    _post(db, channel, 30)

    assert estimate_input_posts(db, NOW) == 1
