from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

from core.config import Settings, get_settings
from core.db.models import Channel, Digest, Extraction, Post, Prompt, PromptSnapshot
from core.db.settings import get_setting, set_setting
from core.digest.build import DIGEST_LOCK_KEY, estimate_input_posts
from core.digest.schedule import due_slot
from core.llm_gateway import (
    BudgetExceeded,
    LLMBadResponse,
    LLMError,
    LLMRejected,
    LLMResult,
    PeakHoursDeferred,
)
from web.app import app
from web.deps import get_app_settings, get_llm, get_session
from web.routes.digests import PAGE_SIZE, story_views

SETTINGS = Settings(
    database_url="postgresql://x/x", tg_api_id=1, tg_api_hash="h", tg_session_path="/nonexistent/s"
)


@pytest.fixture
def client(db: Session, monkeypatch) -> Iterator[TestClient]:
    monkeypatch.setattr("web.templating.session_factory", lambda: nullcontext(db))
    app.dependency_overrides[get_session] = lambda: db
    app.dependency_overrides[get_app_settings] = lambda: SETTINGS
    yield TestClient(app, follow_redirects=False)
    app.dependency_overrides.clear()


class FakeLLM:
    """Returns one scripted answer (dict, or an exception to raise) per call."""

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


def use_llm(llm) -> None:
    app.dependency_overrides[get_llm] = lambda: llm


def make_channel(db: Session, n=1, **kw) -> Channel:
    values = dict(tg_id=9000 + n, username=f"dig{n}", title=f"Канал {n}", status="active") | kw
    channel = Channel(**values)
    db.add(channel)
    db.flush()
    return channel


def make_post(db: Session, channel: Channel, n: int, url="auto", **kw) -> Post:
    post = Post(
        channel_id=channel.id,
        tg_msg_id=n,
        date=kw.pop("date", datetime(2026, 1, 1, tzinfo=UTC)),
        text="text",
        url=f"https://t.me/{channel.username}/{n}" if url == "auto" else url,
        **kw,
    )
    db.add(post)
    db.flush()
    return post


def make_digest(db: Session, stories=None, created_at=None, **kw) -> Digest:
    created = created_at or datetime(2026, 11, 1, 5, 0, tzinfo=UTC)
    digest = Digest(
        created_at=created,
        period_from=kw.pop("period_from", created - timedelta(hours=12)),
        period_to=kw.pop("period_to", created),
        content={"stories": stories or [], "model": "fake", "input_posts": 3},
        cost_usd=kw.pop("cost_usd", 0.0123),
        **kw,
    )
    db.add(digest)
    db.flush()
    return digest


def story(key="s1", positions=None, **kw) -> dict:
    return {"key": key, "title": f"Сюжет {key}", "positions": positions or [], **kw}


# --- pages ---


@pytest.mark.parametrize("path", ["/", "/digests"])
def test_no_digests_shows_hint(client, path):
    response = client.get(path)
    assert response.status_code == 200
    assert "Сводок пока нет" in response.text
    assert "08:30, 19:00" in response.text  # digest_times
    assert "Построить сейчас" in response.text


def test_digest_renders_stories_with_links(client, db):
    c1 = make_channel(db, 1, role_main="эксперт", role_extra="аналитик")
    c2 = make_channel(db, 2, title=None)
    with_url = make_post(db, c1, 11)
    no_url = make_post(db, c2, 22, url=None)
    digest = make_digest(
        db,
        [
            story(
                "oil",
                [
                    {"channel_id": c1.id, "post_ids": [with_url.id], "text": "Нефть дорожает"},
                    {"channel_id": c2.id, "post_ids": [no_url.id, 99999], "text": "Нет, дешевеет"},
                ],
                what_happened="Цены на нефть изменились",
                disagreement="Каналы спорят о причинах",
                new_vs_previous="Добавилась позиция второго канала",
                continues="Сюжет про ОПЕК+",
            )
        ],
        period_from=datetime(2026, 11, 1, 17, 0, tzinfo=UTC),  # 21:00 Tbilisi
        period_to=datetime(2026, 11, 2, 4, 30, tzinfo=UTC),  # 08:30 Tbilisi
    )

    page = client.get(f"/digests/{digest.id}")

    assert page.status_code == 200
    text = page.text
    assert "Сводка за период 01.11.2026 21:00–02.11.2026 08:30 (Тбилиси)" in text
    assert "Сюжет oil" in text
    assert "Цены на нефть изменились" in text
    assert "Каналы спорят о причинах" in text and "Расхождения" in text
    assert "Добавилась позиция второго канала" in text and "Что нового" in text
    assert "Сюжет про ОПЕК+" in text
    assert "Канал 1" in text and "эксперт, аналитик" in text
    assert "@dig2" in text  # no title: username
    assert 'href="https://t.me/dig1/11"' in text and ">пост 11</a>" in text
    assert f'href="/channels/{c2.id}"' in text  # post without url: the channel page
    assert "пост 99999" in text and 'href="https://t.me/dig99999' not in text
    assert "$0.0123" in text
    assert "отправлено в Telegram: нет" in text


def test_sent_digest_is_marked(client, db):
    digest = make_digest(db, sent_at=datetime(2026, 11, 1, 5, 1, tzinfo=UTC))
    assert "отправлено в Telegram: да" in client.get(f"/digests/{digest.id}").text


def test_empty_stories_message(client, db):
    digest = make_digest(db, [])
    assert "В этом периоде сюжетов нет" in client.get(f"/digests/{digest.id}").text


def test_unknown_digest_is_404(client):
    assert client.get("/digests/987654").status_code == 404


def test_index_shows_latest_and_list(client, db):
    old = make_digest(
        db, [story("old")], created_at=datetime(2026, 11, 1, 5, 0, tzinfo=UTC), cost_usd=0.5
    )
    new = make_digest(
        db, [story("new"), story("new2")], created_at=datetime(2026, 11, 2, 5, 0, tzinfo=UTC)
    )

    for path in ("/", "/digests"):
        text = client.get(path).text
        assert "Сюжет new" in text and "Сюжет old" not in text
        assert "Прошлые сводки" in text
        assert f'href="/digests/{old.id}"' in text and f'href="/digests/{new.id}"' in text
        assert text.count('class="active-row"') == 1
        assert "$0.5000" in text  # the cost of the old one is in the list

    opened = client.get(f"/digests/{old.id}").text
    assert "Сюжет old" in opened and "Сюжет new" not in opened
    assert opened.count('class="active-row"') == 1


def test_list_is_paged_by_50(client, db):
    base = datetime(2026, 10, 1, tzinfo=UTC)
    for i in range(PAGE_SIZE + 1):
        make_digest(db, created_at=base + timedelta(hours=i))

    first = client.get("/digests").text
    assert first.count('href="/digests/') == PAGE_SIZE
    assert "старее" in first and "новее" not in first
    second = client.get("/digests?page=2").text
    assert second.count('href="/digests/') == 1
    assert "новее" in second and "старее" not in second


def test_menu_item_is_active_on_digest_pages(client, db):
    digest = make_digest(db)
    for path in ("/", "/digests", f"/digests/{digest.id}"):
        text = client.get(path).text
        assert '<a href="/" class="active" aria-current="page">Сводка</a>' in text
    assert '<a href="/" class="active"' not in client.get("/channels").text


# --- story_views ---


def test_story_views_missing_data_is_tolerated(db):
    channel = make_channel(db, 3, title=None, username=None)
    views = story_views(
        db,
        {
            "stories": [
                {"key": "k", "positions": [{"channel_id": channel.id, "post_ids": [123456]}]},
                {"key": "x", "title": "T", "positions": [{"channel_id": 424242, "text": "t"}]},
            ]
        },
    )
    assert views[0]["title"] == "k"
    assert views[0]["positions"][0]["channel_name"] == f"канал {channel.id}"
    assert views[0]["positions"][0]["links"] == [
        {"label": "пост 123456", "url": None, "external": False}
    ]
    assert views[1]["positions"][0]["channel_name"] == "канал 424242"
    assert story_views(db, {}) == []


# --- build now ---


def add_prompt(db: Session) -> None:
    if db.scalar(select(Prompt).where(Prompt.kind == "digest", Prompt.is_active)) is None:
        db.add(Prompt(kind="digest", version=9002, text="ПРОМПТ СВОДКИ", is_active=True))
        db.flush()


def add_input_post(db: Session, channel: Channel, n: int) -> Post:
    """A done post with a current extraction, an hour old (inside the default period)."""
    post = make_post(
        db, channel, n, date=datetime.now(UTC) - timedelta(hours=1, minutes=n), status="done"
    )
    if db.get(PromptSnapshot, "web-digest-test") is None:
        db.add(PromptSnapshot(hash="web-digest-test", text="p"))
        db.flush()
    db.add(
        Extraction(
            post_id=post.id,
            snapshot_hash="web-digest-test",
            model="m",
            data={"summary": "Итог", "claims": []},
            is_current=True,
        )
    )
    db.flush()
    return post


def answer(channel: Channel, post: Post) -> dict:
    position = {"channel_id": channel.id, "post_ids": [post.id], "text": "позиция"}
    return {"stories": [story("a", [position])]}


def test_button_shows_estimate(client, db):
    channel = make_channel(db)
    for n in (1, 2):
        add_input_post(db, channel, n)
    text = client.get("/").text
    assert "Построить сейчас (≈ $0.0010, 2 поста)" in text  # fallback 0.0005 $ per post
    assert 'hx-post="/digests/build"' in text and "hx-confirm" in text


def test_build_now_creates_digest_and_redirects(client, db):
    add_prompt(db)
    channel = make_channel(db)
    post = add_input_post(db, channel, 1)
    llm = FakeLLM(answer(channel, post))
    use_llm(llm)

    response = client.post("/digests/build")

    digest = db.scalar(select(Digest))
    assert response.status_code == 303
    assert response.headers["location"] == f"/digests/{digest.id}"
    assert len(llm.calls) == 1 and llm.calls[0]["purpose"] == "digest"
    assert [s["key"] for s in digest.content["stories"]] == ["a"]
    assert digest.sent_at is None  # the bot is for the schedule only
    page = client.get(response.headers["location"])
    assert "Сюжет a" in page.text and "позиция" in page.text


def test_build_now_htmx_redirect_header(client, db):
    add_prompt(db)
    channel = make_channel(db)
    post = add_input_post(db, channel, 1)
    use_llm(FakeLLM(answer(channel, post)))

    response = client.post("/digests/build", headers={"HX-Request": "true"})

    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == f"/digests/{db.scalar(select(Digest.id))}"


def test_build_now_without_posts_answers_400(client, db):
    add_prompt(db)
    llm = FakeLLM()
    use_llm(llm)
    response = client.post("/digests/build")
    assert response.status_code == 400
    assert "Нет новых постов для сводки" in response.text
    assert llm.calls == []
    assert db.scalar(select(func.count()).select_from(Digest)) == 0


def test_home_count_matches_waiting_posts_including_old_publication_date(client, db):
    channel = make_channel(db)
    add_input_post(db, channel, 1)
    old = add_input_post(db, channel, 2)
    old.date = datetime.now(UTC) - timedelta(days=30)  # published long ago, collected just now
    db.flush()

    assert estimate_input_posts(db, datetime.now(UTC)) == 2
    assert "Построить сейчас (≈ $0.0010, 2 поста)" in client.get("/").text


def test_build_now_marks_posts_and_repeat_does_not_call_llm(client, db):
    add_prompt(db)
    channel = make_channel(db)
    post = add_input_post(db, channel, 1)
    old = add_input_post(db, channel, 2)
    old.date = datetime.now(UTC) - timedelta(days=30)
    db.flush()
    llm = FakeLLM(answer(channel, post))
    use_llm(llm)

    first = client.post("/digests/build")

    assert first.status_code == 303
    assert len(llm.calls) == 1
    assert estimate_input_posts(db, datetime.now(UTC)) == 0
    assert "Построить сейчас (≈ $0.0000, 0 постов)" in client.get("/").text

    again = client.post("/digests/build")

    assert again.status_code == 400
    assert "Нет новых постов для сводки" in again.text
    assert len(llm.calls) == 1  # no second model call
    assert db.scalar(select(func.count()).select_from(Digest)) == 1


@pytest.mark.parametrize(
    ("script", "text"),
    [
        ([BudgetExceeded("limit")], "лимит"),
        ([PeakHoursDeferred("peak")], "часы пик"),
        ([LLMError("boom")], "Ошибка обращения"),
        ([LLMBadResponse("bad"), LLMBadResponse("bad")], "Не удалось получить сводку"),
    ],
)
def test_build_now_llm_errors_answer_400(client, db, script, text):
    add_prompt(db)
    channel = make_channel(db)
    add_input_post(db, channel, 1)
    use_llm(FakeLLM(*script))

    response = client.post("/digests/build")

    assert response.status_code == 400
    assert text in response.text
    assert db.scalar(select(func.count()).select_from(Digest)) == 0


def test_build_now_without_active_prompt(client, db):
    channel = make_channel(db)
    add_input_post(db, channel, 1)
    use_llm(FakeLLM())
    # Remove any active digest prompt the migrated database may hold (rolled back after the test).
    for prompt in db.scalars(select(Prompt).where(Prompt.kind == "digest")):
        prompt.is_active = False
    db.flush()

    response = client.post("/digests/build")

    assert response.status_code == 400
    assert "Нет активного промпта сводки" in response.text


def test_build_now_rejected_request_shows_error_and_creates_nothing(client, db):
    add_prompt(db)
    channel = make_channel(db)
    add_input_post(db, channel, 1)
    use_llm(FakeLLM(LLMRejected("Запрос отклонён DeepSeek (HTTP 400): bad input")))

    response = client.post("/digests/build")

    assert response.status_code == 400
    assert "Ошибка обращения к LLM" in response.text
    assert "HTTP 400" in response.text
    assert db.scalar(select(func.count()).select_from(Digest)) == 0


# --- error of the automatic digest on the home page ---


def open_slot(db: Session) -> datetime:
    """Make a digest slot due right now (an hour ago, Tbilisi time) and return it (UTC)."""
    tz = ZoneInfo(get_settings().app_tz)
    now = datetime.now(UTC)
    set_setting(db, "digest_times", [(now - timedelta(hours=1)).astimezone(tz).strftime("%H:%M")])
    slot = due_slot(now, get_setting(db, "digest_times"), tz, None)
    assert slot is not None
    return slot


def test_home_shows_error_of_current_slot(client, db):
    slot = open_slot(db)
    set_setting(
        db,
        "digest_attempts",
        {
            "slot": slot.isoformat(),
            "count": 1,
            "last_at": datetime.now(UTC).isoformat(),
            "error": "Запрос отклонён DeepSeek (HTTP 400): <b>bad</b>",
        },
    )

    text = client.get("/").text

    assert "Последняя попытка автоматической сводки не удалась: Запрос отклонён DeepSeek" in text
    assert "&lt;b&gt;bad&lt;/b&gt;" in text  # escaped


def test_home_without_attempts_has_no_error(client, db):
    open_slot(db)
    assert "Последняя попытка автоматической сводки" not in client.get("/").text


def test_home_hides_error_of_another_slot(client, db):
    slot = open_slot(db)
    set_setting(
        db,
        "digest_attempts",
        {
            "slot": (slot - timedelta(hours=12)).isoformat(),
            "count": 3,
            "last_at": datetime.now(UTC).isoformat(),
            "error": "старая ошибка",
        },
    )
    assert "старая ошибка" not in client.get("/").text


@pytest.mark.parametrize("page", ["0", "-1", "10001", str(10**20)])
def test_page_out_of_range_is_422(client, db, page):
    digest = make_digest(db)
    for url in ("/", "/digests", f"/digests/{digest.id}"):
        assert client.get(url, params={"page": page}).status_code == 422


def test_build_now_while_digest_is_being_built_elsewhere_answers_400(client, db, migrated_db_url):
    add_prompt(db)
    channel = make_channel(db)
    post = add_input_post(db, channel, 1)
    llm = FakeLLM(answer(channel, post))
    use_llm(llm)
    db.commit()  # the 400 path rolls back: keep the prepared rows
    engine = create_engine(migrated_db_url)
    holder = engine.connect()
    holder.execute(text("SELECT pg_advisory_lock(:k)"), {"k": DIGEST_LOCK_KEY})
    try:
        response = client.post("/digests/build")
        assert response.status_code == 400
        assert "Сводка уже собирается — обновите страницу через минуту" in response.text
        assert llm.calls == []
        assert db.scalar(select(func.count()).select_from(Digest)) == 0
    finally:
        holder.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": DIGEST_LOCK_KEY})
        holder.close()
        engine.dispose()

    assert client.post("/digests/build").status_code == 303
    assert len(llm.calls) == 1


def test_left_posts_shown_when_positive(client, db):
    digest = make_digest(db)
    digest.content = {**digest.content, "left_posts": 2}
    db.flush()

    assert "Ждут следующей сводки" in client.get(f"/digests/{digest.id}").text


def test_left_posts_hidden_when_zero_or_missing(client, db):
    old = make_digest(db)  # an old digest: no `left_posts` key
    assert "Ждут следующей сводки" not in client.get(f"/digests/{old.id}").text

    zero = make_digest(db, created_at=datetime(2026, 11, 1, 6, 0, tzinfo=UTC))
    zero.content = {**zero.content, "left_posts": 0}
    db.flush()
    assert "Ждут следующей сводки" not in client.get(f"/digests/{zero.id}").text


def test_first_and_echo_lines_shown(client, db):
    c1 = make_channel(db, 1)
    c2 = make_channel(db, 2)
    c3 = make_channel(db, 3, title=None)
    first = make_post(db, c1, 11)
    echo_url = make_post(db, c2, 22)
    echo_no_url = make_post(db, c3, 33, url=None)
    digest = make_digest(
        db,
        [
            story(
                "oil",
                first_post_id=first.id,
                echo=[
                    {"channel_id": c2.id, "post_id": echo_url.id},
                    {"channel_id": c3.id, "post_id": echo_no_url.id},
                ],
            )
        ],
    )

    text = client.get(f"/digests/{digest.id}").text

    assert "Первым написал:</b> Канал 1 (<a" in text
    assert 'href="https://t.me/dig1/11" target="_blank" rel="noopener"' in text
    assert "Переслали:" in text and "Канал 2 (<a" in text
    assert 'href="https://t.me/dig2/22" target="_blank" rel="noopener"' in text
    assert "@dig3" in text  # no url: the name without a link
    assert "dig3/33" not in text
    assert 'href="/digests/' in text and text.count('href="/digests/') == 1  # only the list row


def test_first_and_echo_lines_load_posts_in_one_query(client, db):
    c1 = make_channel(db, 1)
    c2 = make_channel(db, 2)
    posts = [make_post(db, c1, 10 + i) for i in range(3)]
    echo_post = make_post(db, c2, 50)
    stories = [
        story(f"s{i}", first_post_id=p.id, echo=[{"channel_id": c2.id, "post_id": echo_post.id}])
        for i, p in enumerate(posts)
    ]
    selects = []
    from sqlalchemy import event

    def count(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append(statement)

    event.listen(db.get_bind(), "before_cursor_execute", count)
    try:
        views = story_views(db, {"stories": stories})
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", count)

    assert len(selects) == 2
    assert [v["first"]["channel_name"] for v in views] == ["Канал 1"] * 3
    assert views[0]["echo"] == [{"channel_name": "Канал 2", "url": "https://t.me/dig2/50"}]


def test_first_and_echo_lines_absent_in_old_digest(client, db):
    c1 = make_channel(db, 1)
    post = make_post(db, c1, 11)
    digest = make_digest(
        db, [story("oil", [{"channel_id": c1.id, "post_ids": [post.id], "text": "Нефть"}])]
    )

    text = client.get(f"/digests/{digest.id}").text

    assert "Первым написал" not in text and "Переслали" not in text


def test_cross_side_and_full_story_link_shown(client, db):
    c1 = make_channel(db, 1)
    post = make_post(db, c1, 11)
    positions = [{"channel_id": c1.id, "post_ids": [post.id], "text": "Нефть"}]
    digest = make_digest(
        db,
        [
            story(
                "oil",
                positions,
                cross_side="Каналы сторон a и b сходятся: квоты изменены",
                story_id=42,
            )
        ],
    )

    text = client.get(f"/digests/{digest.id}").text

    assert "Сходятся стороны" in text
    assert "Каналы сторон a и b сходятся: квоты изменены" in text
    assert '<a href="/stories/42">Сюжет целиком</a>' in text
    assert text.count('href="/digests/') == 1  # only the list row


def test_cross_side_and_full_story_link_absent_in_old_digest(client, db):
    c1 = make_channel(db, 1)
    post = make_post(db, c1, 11)
    positions = [{"channel_id": c1.id, "post_ids": [post.id], "text": "Нефть"}]
    old = make_digest(db, [story("oil", positions)])
    empty = make_digest(db, [story("oil", positions, cross_side=None, story_id=True)])

    for digest in (old, empty):
        text = client.get(f"/digests/{digest.id}").text
        assert "Сходятся стороны" not in text
        assert "Сюжет целиком" not in text
        assert 'href="/stories/' not in text


def test_story_views_first_and_echo_tolerate_garbage(db):
    c1 = make_channel(db, 1)
    views = story_views(
        db,
        {
            "stories": [
                story(
                    first_post_id=99999,
                    echo=["x", {"channel_id": c1.id, "post_id": "bad"}, {"channel_id": True}],
                )
            ]
        },
    )

    assert views[0]["first"] is None
    assert views[0]["echo"][0] == {"channel_name": "Канал 1", "url": None}
    assert views[0]["echo"][1]["url"] is None
