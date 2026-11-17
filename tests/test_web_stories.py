from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from core.config import Settings
from core.db.models import Digest, Story, StoryPost, Thesis, ThesisClaim
from core.digest.stories import STORY_ACTIVE_DAYS
from tests.test_web_digests import make_channel, make_digest, make_post
from web.app import app
from web.deps import get_app_settings, get_session
from web.routes.stories import STORIES_PAGE_SIZE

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


def make_story(db: Session, key="oil", title="Нефть", days_ago=0.0) -> Story:
    seen = datetime.now(UTC) - timedelta(days=days_ago)
    story = Story(key=key, title=title, first_seen_at=seen - timedelta(days=1), last_seen_at=seen)
    db.add(story)
    db.flush()
    return story


def link(db: Session, story: Story, digest: Digest, *posts) -> None:
    for post in posts:
        db.add(StoryPost(story_id=story.id, post_id=post.id, digest_id=digest.id))
    db.flush()


def test_empty_list_renders_hint(client):
    response = client.get("/stories")
    assert response.status_code == 200
    assert "Активных сюжетов пока нет" in response.text


def test_list_shows_active_stories_newest_first_with_counts_and_sides(client, db):
    a = make_channel(db, 1, side_code="east")
    b = make_channel(db, 2, side_code="east")
    c = make_channel(db, 3)
    digest = make_digest(db)
    fresh = make_story(db, "fresh", "Свежий сюжет", days_ago=0)
    older = make_story(db, "older", "Прошлый сюжет", days_ago=3)
    make_story(db, "stale", "Старый сюжет", days_ago=STORY_ACTIVE_DAYS + 1)
    link(db, fresh, digest, make_post(db, a, 1), make_post(db, b, 2), make_post(db, c, 3))
    link(db, older, digest, make_post(db, c, 4))

    text = client.get("/stories").text

    assert "Старый сюжет" not in text
    assert text.index("Свежий сюжет") < text.index("Прошлый сюжет")
    assert f'href="/stories/{fresh.id}"' in text
    assert "east: 2" in text
    assert "не задана: 1" in text


def test_list_is_paged_by_50(client, db):
    for i in range(STORIES_PAGE_SIZE + 1):
        make_story(db, f"s{i}", f"Сюжет {i:03d}", days_ago=i / 1000)

    first = client.get("/stories").text
    second = client.get("/stories?page=2").text

    assert first.count('href="/stories/') == STORIES_PAGE_SIZE
    assert second.count('href="/stories/') == 1
    assert "Сюжет 050" in second
    assert "/stories?page=2" in first
    assert "/stories?page=1" in second


@pytest.mark.parametrize("page", ["0", "-1", "10001", str(10**20)])
def test_page_out_of_range_is_422(client, db, page):
    story = make_story(db)
    assert client.get(f"/stories?page={page}").status_code == 422
    assert client.get(f"/stories/{story.id}?page={page}").status_code == 422


def test_unknown_story_is_404(client):
    assert client.get("/stories/999999").status_code == 404


def test_detail_shows_feed_by_digests_and_matrix(client, db):
    a = make_channel(db, 1, side_code="east", title="Восток-1")
    b = make_channel(db, 2, title="Без стороны")
    old = make_digest(db, created_at=datetime(2026, 11, 1, 5, tzinfo=UTC))
    new = make_digest(db, created_at=datetime(2026, 11, 2, 5, tzinfo=UTC))
    story = make_story(db)
    old.content = {"stories": [{"story_id": story.id, "key": "oil", "what_happened": "Старое"}]}
    new.content = {"stories": [{"story_id": story.id, "key": "oil", "what_happened": "Новое"}]}
    db.flush()
    p1 = make_post(db, a, 1)
    p2 = make_post(db, b, 2, url=None)
    link(db, story, old, p1)
    link(db, story, new, p2)
    thesis = Thesis(story_id=story.id, text="Цены вырастут")
    db.add(thesis)
    db.flush()
    db.add(
        ThesisClaim(
            thesis_id=thesis.id,
            post_id=p1.id,
            claim_local_id="c1",
            channel_id=a.id,
            stance="support",
            digest_id=new.id,
        )
    )
    db.add(
        ThesisClaim(
            thesis_id=thesis.id,
            post_id=p2.id,
            claim_local_id="c1",
            channel_id=b.id,
            stance="oppose",
            digest_id=new.id,
        )
    )
    db.flush()

    text = client.get(f"/stories/{story.id}").text

    assert text.index("Новое") < text.index("Старое")
    assert f'href="/digests/{new.id}"' in text
    assert "Цены вырастут" in text
    assert "Сторона: east" in text
    assert "Сторона: не задана" in text
    assert 'href="https://t.me/dig1/1"' in text  # cell and feed link to the post
    assert f'href="/channels/{b.id}"' in text  # a post without url links to the channel


def test_detail_without_theses_or_digests_renders_hints(client, db):
    story = make_story(db)
    text = client.get(f"/stories/{story.id}").text
    assert "Тезисов по сюжету пока нет" in text
    assert "В сводках этого сюжета нет постов" in text
