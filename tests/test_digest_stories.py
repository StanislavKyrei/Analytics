import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from core.db.models import (
    Channel,
    Digest,
    Extraction,
    Post,
    Prompt,
    PromptSnapshot,
    Story,
    StoryPost,
    Thesis,
    ThesisClaim,
)
from core.digest.build import build_digest, trial_digest
from core.digest.stories import (
    PREVIOUS_STORIES_MAX,
    STORY_ACTIVE_DAYS,
    active_stories,
    previous_stories,
    save_stories,
    story_detail,
    story_list,
    thesis_matrix,
)
from core.llm_gateway import LLMResult

NOW = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)
_counter = {"n": 0}


class FakeLLM:
    def __init__(self, *script):
        self.script = list(script)
        self.calls: list[dict] = []

    def __call__(self, session, **kwargs):
        self.calls.append(kwargs)
        return LLMResult(text="", data=self.script.pop(0), cost_usd=0.01, model="fake")


def _channel(db) -> Channel:
    _counter["n"] += 1
    channel = Channel(status="active", username=f"stch{_counter['n']}", title=f"К{_counter['n']}")
    db.add(channel)
    db.flush()
    return channel


def _post(db, channel, hours_ago) -> Post:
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
    if db.get(PromptSnapshot, "digest-stories-test") is None:
        db.add(PromptSnapshot(hash="digest-stories-test", text="p"))
        db.flush()
    db.add(
        Extraction(
            post_id=post.id,
            snapshot_hash="digest-stories-test",
            model="m",
            data={"summary": "Итог", "claims": []},
            is_current=True,
        )
    )
    db.flush()
    return post


def _prompt(db) -> None:
    if db.scalar(select(Prompt).where(Prompt.kind == "digest", Prompt.is_active)) is None:
        db.add(Prompt(kind="digest", version=9001, text="ПРОМПТ СВОДКИ", is_active=True))
        db.flush()


def _story_row(db, key, title, last_seen_at) -> Story:
    row = Story(key=key, title=title, first_seen_at=last_seen_at, last_seen_at=last_seen_at)
    db.add(row)
    db.flush()
    return row


def _digest(db, created_at=NOW) -> Digest:
    row = Digest(
        created_at=created_at,
        period_from=created_at - timedelta(hours=12),
        period_to=created_at,
        content={"stories": []},
    )
    db.add(row)
    db.flush()
    return row


def _answer_story(key, channel, posts, title=None):
    return {
        "key": key,
        "title": title or f"Заголовок {key}",
        "positions": [{"channel_id": channel.id, "post_ids": [p.id for p in posts], "text": "т"}],
    }


def _links(db, story_id) -> list[int]:
    return sorted(db.scalars(select(StoryPost.post_id).where(StoryPost.story_id == story_id)))


def test_active_stories_window_order_and_limits(db):
    _story_row(db, "fresh", "Свежий", NOW - timedelta(hours=1))
    _story_row(db, "mid", "Средний", NOW - timedelta(days=STORY_ACTIVE_DAYS - 1))
    _story_row(db, "stale", "Старый", NOW - timedelta(days=STORY_ACTIVE_DAYS + 1))

    assert [s.key for s in active_stories(db, NOW)] == ["fresh", "mid"]
    assert [s.key for s in active_stories(db, NOW, limit=1)] == ["fresh"]
    # `before`: only the stories last seen strictly before the moment.
    assert [s.key for s in active_stories(db, NOW, before=NOW - timedelta(hours=1))] == ["mid"]


def test_previous_stories_up_to_40_freshest_of_14_days(db):
    for i in range(PREVIOUS_STORIES_MAX + 5):
        _story_row(db, f"s{i}", f"С{i}", NOW - timedelta(days=13, minutes=i))
    _story_row(db, "stale", "Старый", NOW - timedelta(days=15))

    result = previous_stories(db, NOW)

    assert len(result) == PREVIOUS_STORIES_MAX
    assert result[0] == {"key": "s0", "title": "С0"}
    assert "stale" not in [s["key"] for s in result]


def test_new_key_creates_a_story(db):
    channel = _channel(db)
    p1, p2 = _post(db, channel, 3), _post(db, channel, 2)
    digest = _digest(db)
    stories = [_answer_story("oil", channel, [p1, p2, p1])]

    saved = save_stories(db, digest, stories, NOW)

    row = db.scalar(select(Story).where(Story.key == "oil"))
    assert (row.title, row.first_seen_at, row.last_seen_at) == ("Заголовок oil", NOW, NOW)
    assert saved == [{**stories[0], "story_id": row.id}]
    assert "story_id" not in stories[0]  # the input is not mutated
    assert _links(db, row.id) == sorted([p1.id, p2.id])
    digest_ids = set(db.scalars(select(StoryPost.digest_id).where(StoryPost.story_id == row.id)))
    assert digest_ids == {digest.id}
    assert save_stories(db, digest, [], NOW) == []


def test_same_key_continues_the_story_without_duplicate_links(db):
    channel = _channel(db)
    p1, p2 = _post(db, channel, 30), _post(db, channel, 2)
    first = _digest(db, NOW - timedelta(days=1))
    old_story = _answer_story("oil", channel, [p1], "Старый заголовок")
    save_stories(db, first, [old_story], first.created_at)
    row = db.scalar(select(Story).where(Story.key == "oil"))
    second = _digest(db)
    new_story = _answer_story("oil", channel, [p1, p2], "Новый")

    saved = save_stories(db, second, [new_story], NOW)
    again = save_stories(db, second, [new_story], NOW)

    assert saved[0]["story_id"] == again[0]["story_id"] == row.id
    assert saved[0]["key"] == "oil"
    db.refresh(row)
    assert row.title == "Новый"
    assert row.last_seen_at == NOW
    assert row.first_seen_at == NOW - timedelta(days=1)
    assert db.scalar(select(func.count()).select_from(Story)) == 1
    assert _links(db, row.id) == sorted([p1.id, p2.id])
    # The earlier link keeps the digest that added it.
    kept = select(StoryPost.digest_id).where(
        StoryPost.story_id == row.id, StoryPost.post_id == p1.id
    )
    assert db.scalar(kept) == first.id


def test_key_of_an_inactive_story_gets_a_suffix_and_a_new_story(db):
    channel = _channel(db)
    post = _post(db, channel, 2)
    stale = _story_row(db, "oil", "Давний", NOW - timedelta(days=STORY_ACTIVE_DAYS + 1))
    _story_row(db, "oil-2", "Занято", NOW - timedelta(days=100))
    digest = _digest(db)
    stories = [_answer_story("oil", channel, [post]), _answer_story("oil-3", channel, [post])]

    saved = save_stories(db, digest, stories, NOW)

    # `oil-2` is taken in the base, `oil-3` by the answer itself.
    assert saved[0]["key"] == "oil-4"
    assert saved[0]["story_id"] != stale.id
    assert saved[1]["key"] == "oil-3"
    db.refresh(stale)
    assert stale.title == "Давний"
    assert _links(db, stale.id) == []
    assert _links(db, saved[0]["story_id"]) == [post.id]
    assert db.get(Story, saved[0]["story_id"]).title == "Заголовок oil"


def test_story_seen_exactly_at_the_window_edge_is_active(db):
    channel = _channel(db)
    post = _post(db, channel, 2)
    row = _story_row(db, "oil", "Т", NOW - timedelta(days=STORY_ACTIVE_DAYS))

    saved = save_stories(db, _digest(db), [_answer_story("oil", channel, [post])], NOW)

    assert saved[0]["story_id"] == row.id


def test_build_digest_writes_story_id_and_continues_by_key(db):
    _prompt(db)
    channel = _channel(db)
    p1 = _post(db, channel, 3)
    llm = FakeLLM({"stories": [_answer_story("oil", channel, [p1], "Нефть")]})

    digest = build_digest(db, NOW, llm=llm)

    story = digest.content["stories"][0]
    row = db.scalar(select(Story).where(Story.key == "oil"))
    assert story["story_id"] == row.id
    assert story["key"] == "oil"
    assert json.loads(llm.calls[0]["user"])["previous_stories"] == []
    assert _links(db, row.id) == [p1.id]
    assert db.scalar(select(StoryPost.digest_id).where(StoryPost.story_id == row.id)) == digest.id

    # The next digest sees the story in previous_stories and continues it.
    later = NOW + timedelta(hours=12)
    p2 = _post(db, channel, -6)
    llm2 = FakeLLM({"stories": [_answer_story("oil", channel, [p2], "Нефть: итог")]})
    second = build_digest(db, later, llm=llm2)

    assert json.loads(llm2.calls[0]["user"])["previous_stories"] == [
        {"key": "oil", "title": "Нефть"}
    ]
    assert second.content["stories"][0]["story_id"] == row.id
    db.refresh(row)
    assert (row.title, row.last_seen_at) == ("Нефть: итог", later)
    assert _links(db, row.id) == sorted([p1.id, p2.id])


def test_build_digest_renames_a_key_of_an_inactive_story(db):
    _prompt(db)
    channel = _channel(db)
    post = _post(db, channel, 3)
    old = _story_row(db, "oil", "Давний", NOW - timedelta(days=15))
    llm = FakeLLM({"stories": [_answer_story("oil", channel, [post])]})

    digest = build_digest(db, NOW, llm=llm)

    story = digest.content["stories"][0]
    assert json.loads(llm.calls[0]["user"])["previous_stories"] == []
    assert story["key"] == "oil-2"
    assert story["story_id"] != old.id
    assert db.get(Story, story["story_id"]).key == "oil-2"


def test_trial_digest_does_not_write_stories_and_uses_stories_at_digest_time(db):
    _prompt(db)
    channel = _channel(db)
    post = _post(db, channel, 3)
    _story_row(db, "before", "До сводки", NOW - timedelta(days=2))
    build_digest(db, NOW, llm=FakeLLM({"stories": [_answer_story("oil", channel, [post])]}))
    # A story seen after the digest must not leak into the trial run of that digest.
    _story_row(db, "after", "После сводки", NOW + timedelta(days=1))
    stories_before = db.scalar(select(func.count()).select_from(Story))
    links_before = db.scalar(select(func.count()).select_from(StoryPost))
    prompt = db.scalar(select(Prompt).where(Prompt.kind == "digest"))
    llm = FakeLLM({"stories": [_answer_story("brand-new", channel, [post])]})

    result = trial_digest(db, prompt, llm)

    assert json.loads(llm.calls[0]["user"])["previous_stories"] == [
        {"key": "before", "title": "До сводки"}
    ]
    assert result["new"][0]["key"] == "brand-new"
    assert "story_id" not in result["new"][0]
    assert db.scalar(select(func.count()).select_from(Story)) == stories_before
    assert db.scalar(select(func.count()).select_from(StoryPost)) == links_before


# --- pages: story_list, story_detail, thesis_matrix ---


def _side_channel(db, side_code=None, title=None) -> Channel:
    channel = _channel(db)
    channel.side_code = side_code
    if title:
        channel.title = title
    db.flush()
    return channel


def _claim(db, thesis, post, stance, digest, local_id="c1") -> ThesisClaim:
    row = ThesisClaim(
        thesis_id=thesis.id,
        post_id=post.id,
        claim_local_id=local_id,
        channel_id=post.channel_id,
        stance=stance,
        digest_id=digest.id,
    )
    db.add(row)
    db.flush()
    return row


def _thesis(db, story, text="Тезис") -> Thesis:
    row = Thesis(story_id=story.id, text=text)
    db.add(row)
    db.flush()
    return row


def test_story_list_counts_sides_and_pages(db):
    east1 = _side_channel(db, "east")
    east2 = _side_channel(db, "east")
    free = _side_channel(db)
    digest = _digest(db)
    story = _story_row(db, "oil", "Нефть", NOW - timedelta(hours=1))
    _story_row(db, "older", "Старше", NOW - timedelta(days=2))
    _story_row(db, "stale", "Давний", NOW - timedelta(days=STORY_ACTIVE_DAYS + 1))
    posts = [_post(db, east1, 1), _post(db, east1, 2), _post(db, east2, 3), _post(db, free, 4)]
    for post in posts:
        db.add(StoryPost(story_id=story.id, post_id=post.id, digest_id=digest.id))
    db.flush()

    rows, total = story_list(db, NOW)

    assert total == 2
    assert [r["story"].key for r in rows] == ["oil", "older"]
    assert rows[0]["posts"] == 4
    assert rows[0]["channels"] == 3
    assert [(s["code"], s["label"], s["channels"]) for s in rows[0]["sides"]] == [
        ("east", "east", 2),
        (None, "не задана", 1),
    ]
    assert rows[1]["posts"] == 0 and rows[1]["sides"] == []
    page2, total2 = story_list(db, NOW, page=2, page_size=1)
    assert [r["story"].key for r in page2] == ["older"] and total2 == 2


def test_story_detail_unknown_id_is_none(db):
    assert story_detail(db, 10**9) is None


def test_story_detail_feed_newest_digest_first_with_texts_and_posts(db):
    channel = _side_channel(db, title="Канал А")
    old = _digest(db, NOW - timedelta(days=1))
    new = _digest(db, NOW)
    story = _story_row(db, "oil", "Нефть", NOW)
    old.content = {"stories": [{"story_id": story.id, "what_happened": "Вчера"}]}
    new.content = {"stories": [{"story_id": 0, "what_happened": "Чужой"}]}
    p_old, p_new = _post(db, channel, 30), _post(db, channel, 2)
    db.add_all(
        [
            StoryPost(story_id=story.id, post_id=p_old.id, digest_id=old.id),
            StoryPost(story_id=story.id, post_id=p_new.id, digest_id=new.id),
        ]
    )
    db.flush()

    detail = story_detail(db, story.id)

    assert detail["total"] == 2
    assert [f["digest_id"] for f in detail["feed"]] == [new.id, old.id]
    assert detail["feed"][0]["what_happened"] is None
    assert detail["feed"][1]["what_happened"] == "Вчера"
    item = detail["feed"][1]["posts"][0]
    assert item["post_id"] == p_old.id and item["channel_name"] == "Канал А"
    assert item["url"] == f"/channels/{channel.id}" and item["external"] is False
    assert [f["digest_id"] for f in story_detail(db, story.id, page=2, page_size=1)["feed"]] == [
        old.id
    ]


def test_thesis_matrix_last_position_wins(db):
    channel = _side_channel(db, "east")
    story = _story_row(db, "oil", "Нефть", NOW)
    first, second = _digest(db, NOW - timedelta(days=1)), _digest(db, NOW)
    thesis = _thesis(db, story)
    early, late = _post(db, channel, 5), _post(db, channel, 1)
    late.url = "https://t.me/x/late"
    db.flush()
    _claim(db, thesis, early, "support", first)
    _claim(db, thesis, late, "oppose", second)
    # An older digest written later must not win: the order is by digest_id, then id.
    _claim(db, thesis, early, "support", first, local_id="c2")

    matrix = thesis_matrix(db, story.id)

    cell = matrix["groups"][0]["rows"][0]["cells"][0]
    assert cell == {"stance": "oppose", "url": "https://t.me/x/late"}


def test_thesis_matrix_same_digest_later_id_wins(db):
    channel = _side_channel(db)
    story = _story_row(db, "oil", "Нефть", NOW)
    digest = _digest(db)
    thesis = _thesis(db, story)
    post = _post(db, channel, 1)
    _claim(db, thesis, post, "support", digest, local_id="a")
    _claim(db, thesis, post, "oppose", digest, local_id="b")

    cell = thesis_matrix(db, story.id)["groups"][0]["rows"][0]["cells"][0]

    assert cell["stance"] == "oppose"


def test_thesis_matrix_groups_by_side_with_unset_last_and_empty_cells(db):
    west = _side_channel(db, "west", "Б-канал")
    east_b = _side_channel(db, "east", "Я-канал")
    east_a = _side_channel(db, "east", "А-канал")
    free = _side_channel(db, None, "Без стороны")
    story = _story_row(db, "oil", "Нефть", NOW)
    digest = _digest(db)
    t1, t2 = _thesis(db, story, "Первый"), _thesis(db, story, "Второй")
    _claim(db, t1, _post(db, free, 1), "oppose", digest)
    _claim(db, t1, _post(db, west, 2), "support", digest)
    _claim(db, t2, _post(db, east_b, 3), "support", digest)
    _claim(db, t1, _post(db, east_a, 4), "support", digest)

    matrix = thesis_matrix(db, story.id)

    assert [t["text"] for t in matrix["theses"]] == ["Первый", "Второй"]
    assert [(g["code"], g["label"]) for g in matrix["groups"]] == [
        ("east", "east"),
        ("west", "west"),
        (None, "не задана"),
    ]
    east_rows = matrix["groups"][0]["rows"]
    assert [r["channel_name"] for r in east_rows] == ["А-канал", "Я-канал"]
    assert [c["stance"] for c in east_rows[0]["cells"]] == ["support", None]
    assert [c["stance"] for c in east_rows[1]["cells"]] == [None, "support"]
    assert [c["stance"] for c in matrix["groups"][2]["rows"][0]["cells"]] == ["oppose", None]


def test_thesis_matrix_without_theses_is_empty(db):
    story = _story_row(db, "oil", "Нефть", NOW)
    assert thesis_matrix(db, story.id) == {"theses": [], "groups": []}
