import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, func, select

from core.db.base import Base
from core.db.models import (
    Channel,
    Digest,
    Extraction,
    LlmUsage,
    Post,
    Prompt,
    PromptSnapshot,
    Story,
)
from core.digest.build import (
    STORY_KEY_RE,
    DigestFailed,
    DigestResponse,
    DigestSchemaError,
    add_sources,
    build_digest,
    clean_stories,
    estimate_input_posts,
    parse_digest,
    trial_digest,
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


def _post(db, channel, hours_ago, status="done", **kwargs):
    """A post with a current extraction, published and collected `hours_ago` hours before NOW.

    `created_at=...` (and other Post fields) can be overridden by keyword.
    """
    _counter["n"] += 1
    when = NOW - timedelta(hours=hours_ago)
    fields = {"date": when, "created_at": when, "status": status}
    fields.update(kwargs)
    post = Post(channel_id=channel.id, tg_msg_id=_counter["n"], text="text", **fields)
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
    _post(db, channel, hours_ago=80)  # collected more than 72 h ago
    _post(db, channel, hours_ago=2, status="new")  # not extracted
    _post(db, channel, hours_ago=2, is_backfill=True)  # history, not news
    llm = FakeLLM()

    assert build_digest(db, NOW, llm=llm) is None
    assert llm.calls == []
    assert db.scalar(select(Digest.id)) is None


def test_foreign_post_ids_and_empty_positions_dropped(db):
    _prompt(db)
    c1, c2 = _channel(db), _channel(db)
    p1, p2 = _post(db, c1, 3), _post(db, c2, 2)
    foreign = _post(db, c1, 80)  # too old: not in the input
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


def _clean_input(*posts_by_channel):
    """A digest input with the given (post id, channel id) pairs, all channels present."""
    return {
        "channels": {str(ch): {"title": "t", "role": None} for _, ch in posts_by_channel},
        "posts": [
            {"id": pid, "channel_id": ch, "date": NOW.isoformat()} for pid, ch in posts_by_channel
        ],
    }


def _resp(*stories):
    return DigestResponse.model_validate({"stories": list(stories)})


def _simple(key, post=1, channel=10):
    return {
        "key": key,
        "title": "t",
        "positions": [{"channel_id": channel, "post_ids": [post], "text": "x"}],
    }


def test_clean_stories_drops_post_of_another_channel_and_empty_position():
    digest_input = _clean_input((1, 10), (2, 20))
    response = _resp(
        {
            "key": "oil",
            "title": "t",
            "positions": [
                {"channel_id": 10, "post_ids": [1, 2], "text": "a"},
                {"channel_id": 20, "post_ids": [1], "text": "only a foreign one"},
            ],
        }
    )

    stories = clean_stories(response, digest_input)

    assert [p["post_ids"] for p in stories[0]["positions"]] == [[1]]
    assert stories[0]["positions"][0]["channel_id"] == 10


def test_clean_stories_drops_story_when_all_posts_belong_to_other_channels():
    digest_input = _clean_input((1, 10), (2, 20))
    response = _resp(_simple("oil", post=2, channel=10))

    assert clean_stories(response, digest_input) == []


@pytest.mark.parametrize("bad", ["a/../b", "Нефть", "Oil", "a b", "-oil", "oil\n", "x" * 64, "a?b"])
def test_clean_stories_replaces_unsafe_key_with_story_number(bad):
    digest_input = _clean_input((1, 10))
    response = _resp(_simple("first"), _simple(bad))

    keys = [s["key"] for s in clean_stories(response, digest_input)]

    assert sorted(keys) == ["first", "story-2"]


def test_clean_stories_keys_are_always_valid_and_unique():
    digest_input = _clean_input((1, 10))
    response = _resp(*[_simple(k) for k in ("a/b", "x" * 64, "ok", "ok", " ", "ok")])

    keys = [s["key"] for s in clean_stories(response, digest_input)]

    assert len(set(keys)) == 6
    assert all(STORY_KEY_RE.fullmatch(k) for k in keys)


def test_clean_stories_makes_repeated_keys_unique():
    digest_input = _clean_input((1, 10))
    response = _resp(_simple("oil"), _simple("oil"), _simple("oil"))

    keys = [s["key"] for s in clean_stories(response, digest_input)]

    assert sorted(keys) == ["oil", "oil-2", "oil-3"]


def test_clean_stories_replacement_does_not_take_a_key_of_another_story():
    digest_input = _clean_input((1, 10))
    # Story 1 is invalid and wants story-1, which a later story keeps; the second "oil"
    # wants oil-2, which the last story keeps.
    response = _resp(
        _simple("Нефть"),
        _simple("oil"),
        _simple("oil"),
        _simple("story-1"),
        _simple("oil-2"),
    )

    keys = [s["key"] for s in clean_stories(response, digest_input)]

    assert len(set(keys)) == 5
    assert {"story-1", "oil-2", "oil"} <= set(keys)
    assert all(STORY_KEY_RE.fullmatch(k) for k in keys)


def test_clean_stories_does_not_touch_continues():
    digest_input = _clean_input((1, 10))
    story = _simple("Нефть")
    story["continues"] = "Старый/ключ"

    assert clean_stories(_resp(story), digest_input)[0]["continues"] == "Старый/ключ"


def test_add_sources_echo_one_per_channel_and_first_post(db):
    a, b, c = _channel(db), _channel(db), _channel(db)
    early = _post(db, a, 10)
    late = _post(db, a, 6)
    b_early = _post(db, b, 8, origin_post_id=early.id)
    _post(db, b, 5, origin_post_id=early.id)  # second repost in the same channel
    c_repost = _post(db, c, 7, origin_post_id=late.id)
    _post(db, a, 4, origin_post_id=late.id)  # repost in the channel of the original: not an echo
    stories = [_story("s", [_pos(a, [late, early])]), _story("plain", [_pos(b, [b_early])])]
    snapshot = json.dumps(stories)

    result = add_sources(db, stories)

    assert json.dumps(stories) == snapshot  # the input is not mutated
    assert [s["key"] for s in result] == ["s", "plain"]
    assert result[0]["first_post_id"] == early.id
    assert result[0]["echo"] == [
        {"channel_id": b.id, "post_id": b_early.id},
        {"channel_id": c.id, "post_id": c_repost.id},
    ]
    assert result[0]["title"] == "Заголовок s"
    assert result[1]["first_post_id"] == b_early.id
    assert result[1]["echo"] == []


def test_add_sources_first_post_ties_by_id_and_no_posts(db):
    a = _channel(db)
    p1, p2 = _post(db, a, 3), _post(db, a, 3)
    result = add_sources(db, [_story("s", [_pos(a, [p2, p1])]), _story("empty", [])])
    assert result[0]["first_post_id"] == min(p1.id, p2.id)
    assert result[1] == {**_story("empty", []), "first_post_id": None, "echo": []}
    assert add_sources(db, []) == []


def test_add_sources_uses_two_queries_for_all_stories(db):
    a, b = _channel(db), _channel(db)
    posts = [_post(db, a, h) for h in (5, 4, 3)]
    for post in posts:
        _post(db, b, 1, origin_post_id=post.id)
    stories = [_story(f"s{i}", [_pos(a, [p])]) for i, p in enumerate(posts)]
    db.flush()
    statements = []

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    engine = db.get_bind().engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        result = add_sources(db, stories)
    finally:
        event.remove(engine, "before_cursor_execute", count)

    assert len(statements) == 2
    assert all(len(s["echo"]) == 1 for s in result)


def test_build_digest_and_trial_digest_add_sources(db):
    _prompt(db)
    a, b = _channel(db), _channel(db)
    original = _post(db, a, 3)
    repost = _post(db, b, 2, origin_post_id=original.id)
    answer = {"stories": [_story("s", [_pos(a, [original])])]}

    digest = build_digest(db, NOW, llm=FakeLLM(answer))

    story = digest.content["stories"][0]
    assert story["first_post_id"] == original.id
    assert story["echo"] == [{"channel_id": b.id, "post_id": repost.id}]
    prompt = db.scalar(select(Prompt).where(Prompt.kind == "digest"))
    trial = trial_digest(db, prompt, FakeLLM(answer))
    assert trial["new"][0]["first_post_id"] == original.id
    assert trial["new"][0]["echo"] == [{"channel_id": b.id, "post_id": repost.id}]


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

    assert db.get(Post, post.id).digest_id == digest.id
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


def test_period_is_for_display_and_waiting_posts_are_selected_by_mark(db):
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
    last = Digest(
        created_at=last_to,
        period_from=NOW - timedelta(hours=12),
        period_to=last_to,
        content={"stories": []},
    )
    db.add(last)
    db.add(
        Story(
            key="old-story",
            title="Старый",
            first_seen_at=last_to,
            last_seen_at=last_to,
        )
    )
    db.flush()
    already = _post(db, channel, 8, digest_id=last.id)  # taken by the previous digest
    # Published before the previous digest, collected after it: waits for this one.
    late = _post(db, channel, 8, created_at=NOW - timedelta(hours=3))
    inside = _post(db, channel, 3)
    llm = FakeLLM({"stories": [_story("s", [_pos(channel, [inside])])]})

    assert estimate_input_posts(db, NOW) == 2
    digest = build_digest(db, NOW, llm=llm)

    assert digest.period_from == last_to
    sent = json.loads(llm.calls[0]["user"])
    assert sorted(p["id"] for p in sent["posts"]) == sorted([late.id, inside.id])
    assert already.id not in [p["id"] for p in sent["posts"]]
    assert sent["previous_stories"] == [{"key": "old-story", "title": "Старый"}]
    assert db.get(Post, already.id).digest_id == last.id


def test_selected_posts_are_marked_and_not_taken_twice(db):
    _prompt(db)
    channel = _channel(db)
    p1, p2 = _post(db, channel, 3), _post(db, channel, 2)
    not_extracted = _post(db, channel, 2, status="new")
    llm = FakeLLM({"stories": [_story("s", [_pos(channel, [p1])])]})

    digest = build_digest(db, NOW, llm=llm)

    assert db.get(Post, p1.id).digest_id == digest.id
    assert db.get(Post, p2.id).digest_id == digest.id
    assert db.get(Post, not_extracted.id).digest_id is None
    assert estimate_input_posts(db, NOW) == 0
    assert build_digest(db, NOW + timedelta(hours=1), llm=FakeLLM()) is None


def test_posts_cut_by_the_limit_wait_for_the_next_digest(db, monkeypatch):
    monkeypatch.setattr("core.digest.input.MAX_POSTS", 3)
    _prompt(db)
    channel = _channel(db)
    posts = [_post(db, channel, 40 - i / 100) for i in range(5)]  # posts[0] is the oldest
    llm = FakeLLM({"stories": []})

    digest = build_digest(db, NOW, llm=llm)

    sent = json.loads(llm.calls[0]["user"])
    assert [p["id"] for p in sent["posts"]] == [p.id for p in posts[2:]]
    assert digest.content["input_posts"] == 3
    assert digest.content["left_posts"] == 2
    marked = db.scalars(select(Post.id).where(Post.digest_id == digest.id)).all()
    assert sorted(marked) == sorted(p.id for p in posts[2:])
    assert db.get(Post, posts[0].id).digest_id is None
    assert db.get(Post, posts[1].id).digest_id is None
    assert estimate_input_posts(db, NOW) == 2

    llm2 = FakeLLM({"stories": []})
    second = build_digest(db, NOW + timedelta(hours=1), llm=llm2)

    sent2 = json.loads(llm2.calls[0]["user"])
    assert [p["id"] for p in sent2["posts"]] == [posts[0].id, posts[1].id]
    assert second.content["left_posts"] == 0
    assert db.get(Post, posts[0].id).digest_id == second.id


def test_failed_build_does_not_mark_posts(db):
    _prompt(db)
    channel = _channel(db)
    post = _post(db, channel, 3)

    with pytest.raises(DigestFailed):
        build_digest(db, NOW, llm=FakeLLM({"stories": "x"}, LLMBadResponse("не JSON")))

    assert db.get(Post, post.id).digest_id is None
    assert estimate_input_posts(db, NOW) == 1


def test_save_results_keeps_digest_id_of_a_reextracted_post(db):
    from core.extraction.run import ExtractionBatch, ExtractionItem, save_results

    _prompt(db)
    channel = _channel(db)
    post = _post(db, channel, 3)
    digest = build_digest(db, NOW, llm=FakeLLM({"stories": [_story("s", [_pos(channel, [post])])]}))
    assert db.get(Post, post.id).digest_id == digest.id

    item = ExtractionItem(
        post_id=post.id,
        data={"summary": "Новый", "claims": []},
        quote_ok_share=None,
        skip=False,
        cost_usd=0.0,
    )
    batch = ExtractionBatch(
        prompt_id=None, prefix="p", snapshot_hash="digest-build-test", model="m", cost_usd=0.0
    )
    batch.items.append(item)
    save_results(db, batch)

    db.expire_all()
    assert db.get(Post, post.id).digest_id == digest.id
    assert estimate_input_posts(db, NOW) == 0  # not waiting again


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
    assert story.cross_side is None


def test_parse_digest_reads_cross_side_and_it_survives_the_cleaning():
    data = {
        "stories": [
            {
                "key": "k",
                "title": "T",
                "positions": [{"channel_id": 10, "post_ids": [1], "text": "x"}],
                "cross_side": "Каналы сторон a и b сходятся в факте",
            },
            {
                "key": "k2",
                "title": "T2",
                "positions": [{"channel_id": 10, "post_ids": [1], "text": "x"}],
                "cross_side": None,
            },
        ]
    }

    parsed = parse_digest(data)
    cleaned = clean_stories(parsed, _clean_input((1, 10)))

    assert parsed.stories[0].cross_side == "Каналы сторон a и b сходятся в факте"
    assert parsed.stories[1].cross_side is None
    by_key = {s["key"]: s for s in cleaned}
    assert by_key["k"]["cross_side"] == "Каналы сторон a и b сходятся в факте"
    assert by_key["k2"]["cross_side"] is None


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


def test_estimate_input_posts_equals_posts_of_the_input_without_llm(db):
    _prompt(db)
    channel = _channel(db)
    _post(db, channel, 3)
    _post(db, channel, 30)
    _post(db, channel, 80)  # too old

    estimate = estimate_input_posts(db, NOW)
    llm = FakeLLM({"stories": []})
    build_digest(db, NOW, llm=llm)

    assert estimate == 2
    assert estimate == len(json.loads(llm.calls[0]["user"])["posts"])


class UsageLLM(FakeLLM):
    """Like FakeLLM, but writes an `llm_usage` row per call, as the gateway does."""

    def __call__(self, session, **kwargs):
        session.add(
            LlmUsage(
                purpose=kwargs["purpose"],
                priority=kwargs["priority"],
                model="fake",
                input_tokens=1,
                cached_tokens=0,
                output_tokens=1,
                cost_usd=self.cost,
                ok=True,
                items=kwargs.get("items"),
            )
        )
        session.flush()
        return super().__call__(session, **kwargs)


def _row_counts(db, *, skip=("llm_usage",)):
    return {
        name: db.scalar(select(func.count()).select_from(table))
        for name, table in Base.metadata.tables.items()
        if name not in skip
    }


def test_trial_digest_without_digests_raises(db):
    _prompt(db)
    llm = FakeLLM()
    with pytest.raises(LookupError, match="Сводок ещё нет"):
        trial_digest(db, db.scalar(select(Prompt)), llm)
    assert llm.calls == []


def test_trial_digest_uses_posts_of_the_last_digest_and_saves_nothing(db):
    _prompt(db)
    channel = _channel(db)
    p1, p2 = _post(db, channel, 3), _post(db, channel, 2)
    older = NOW - timedelta(hours=5)
    db.add(Story(key="older", title="Прежний", first_seen_at=older, last_seen_at=older))
    db.flush()
    last_digest = build_digest(
        db, NOW, llm=FakeLLM({"stories": [_story("old", [_pos(channel, [p1, p2])])]})
    )
    waiting = _post(db, channel, 1)  # waits for the next digest, must not enter the trial
    other_prompt = Prompt(kind="digest", version=9002, text="НОВЫЙ ПРОМПТ", is_active=False)
    db.add(other_prompt)
    db.flush()
    before = _row_counts(db)
    usage_before = db.scalar(select(func.count()).select_from(LlmUsage))
    llm = UsageLLM(
        {"stories": [_story("new", [_pos(channel, [p1, waiting]), _pos(channel, [p2])])]}
    )

    result = trial_digest(db, other_prompt, llm)

    assert [s["key"] for s in result["old"]] == ["old"]
    assert [s["key"] for s in result["new"]] == ["new"]
    assert result["new"][0]["positions"][0]["post_ids"] == [p1.id]  # `waiting` is foreign
    assert result["cost_usd"] == pytest.approx(0.01)
    assert result["input_posts"] == 2
    call = llm.calls[0]
    assert call["purpose"] == "digest_trial"
    assert call["priority"] == "daily"
    assert call["system"] == "НОВЫЙ ПРОМПТ"
    sent = json.loads(call["user"])
    assert sorted(p["id"] for p in sent["posts"]) == sorted([p1.id, p2.id])
    assert sent["previous_stories"] == [{"key": "older", "title": "Прежний"}]
    assert _row_counts(db) == before
    assert db.get(Post, waiting.id).digest_id is None
    assert db.get(Post, p1.id).digest_id == last_digest.id
    assert db.scalar(select(func.count()).select_from(LlmUsage)) == usage_before + 1


def test_trial_digest_retries_once_and_fails_like_build(db):
    _prompt(db)
    channel = _channel(db)
    post = _post(db, channel, 3)
    build_digest(db, NOW, llm=FakeLLM({"stories": [_story("s", [_pos(channel, [post])])]}))
    prompt = db.scalar(select(Prompt).where(Prompt.kind == "digest"))

    llm = FakeLLM(LLMBadResponse("bad"), {"stories": []}, cost=0.02)
    assert trial_digest(db, prompt, llm)["new"] == []
    assert len(llm.calls) == 2

    llm = FakeLLM(LLMBadResponse("bad"), {"nope": 1})
    with pytest.raises(DigestFailed):
        trial_digest(db, prompt, llm)
    assert db.scalar(select(func.count()).select_from(Digest)) == 1
