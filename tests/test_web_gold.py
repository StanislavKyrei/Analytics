import json
from collections.abc import Iterator
from contextlib import nullcontext

import pytest
from fastapi.testclient import TestClient
from markupsafe import escape
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import Extraction, GoldItem, GoldRun, Post
from tests.test_web_posts import SETTINGS, claim_data, make_post, save_extraction
from tests.test_web_prompts import make_version
from web.app import app
from web.deps import get_app_settings, get_session


@pytest.fixture
def client(db: Session, monkeypatch) -> Iterator[TestClient]:
    monkeypatch.setattr("web.templating.session_factory", lambda: nullcontext(db))
    app.dependency_overrides[get_session] = lambda: db
    app.dependency_overrides[get_app_settings] = lambda: SETTINGS
    yield TestClient(app, follow_redirects=False)
    app.dependency_overrides.clear()


def make_item(db: Session, post: Post | None = None) -> GoldItem:
    post = post or make_post(db)
    save_extraction(db, post)
    item = GoldItem(post_id=post.id, data=claim_data(post.id))
    db.add(item)
    db.commit()
    return item


# --- list page ---


def test_gold_page_empty(client):
    r = client.get("/gold")
    assert r.status_code == 200
    assert "В эталоне пока нет постов" in r.text
    assert "Прогонов пока не было" in r.text


def test_gold_page_lists_items_and_runs(client, db):
    item = make_item(db)
    prompt = make_version(db, active=True)
    db.add(
        GoldRun(
            prompt_id=prompt.id,
            model="fake-model",
            items=3,
            scores={"items": 3, "missing": 1, "claims_precision": 0.5, "claims_recall": None},
            cost_usd=0.0123,
        )
    )
    db.commit()

    r = client.get("/gold")

    assert r.status_code == 200
    assert f"/gold/{item.id}" in r.text
    assert "Прогноз цены нефти" in r.text
    assert "fake-model" in r.text
    assert f"extraction v{prompt.version}" in r.text
    assert "50%" in r.text
    assert "(без ответа: 1)" in r.text
    assert "$0.0123" in r.text
    assert "—" in r.text  # a missing score


def test_gold_page_paging(client, db, monkeypatch):
    monkeypatch.setattr("web.routes.gold.PAGE_SIZE", 1)
    first = make_item(db)
    other = Post(
        channel_id=db.get(Post, first.post_id).channel_id,
        tg_msg_id=2,
        date=db.get(Post, first.post_id).date,
        text="Второй пост",
        status="done",
    )
    db.add(other)
    db.commit()
    make_item(db, other)
    page1 = client.get("/gold?page=1")
    assert page1.status_code == 200 and "старее" in page1.text and "новее" not in page1.text
    page2 = client.get("/gold?page=2")
    assert page2.status_code == 200 and "новее" in page2.text and "старее" not in page2.text
    assert client.get("/gold?page=0").status_code == 422
    assert client.get(f"/gold?page={10**20}").status_code == 422


# --- "В эталон" button ---


def test_post_block_has_gold_button(client, db):
    post = make_post(db)
    save_extraction(db, post)
    r = client.get(f"/posts/{post.id}/extraction")
    assert "В эталон" in r.text and f"/posts/{post.id}/gold" in r.text


def test_add_to_gold_copies_current_extraction_and_repeat_is_noop(client, db):
    post = make_post(db)
    ex = save_extraction(db, post)

    r = client.post(f"/posts/{post.id}/gold")
    assert r.status_code == 200
    assert "Пост добавлен в эталон" in r.text
    item = db.scalar(select(GoldItem).where(GoldItem.post_id == post.id))
    assert item is not None
    assert item.data["summary"] == ex.data["summary"]
    assert "quote_ok" not in item.data["claims"][0]

    # A hand edit must survive a second press.
    item.data = {**item.data, "summary": "Правка"}
    db.commit()
    r = client.post(f"/posts/{post.id}/gold")
    assert r.status_code == 200 and "Пост уже в эталоне" in r.text
    db.refresh(item)
    assert item.data["summary"] == "Правка"
    assert db.scalar(select(func.count()).select_from(GoldItem)) == 1


def test_add_to_gold_without_extraction_is_400(client, db):
    post = make_post(db, status="error")
    r = client.post(f"/posts/{post.id}/gold")
    assert r.status_code == 400
    assert "нет текущего извлечения" in r.text
    assert db.scalar(select(func.count()).select_from(GoldItem)) == 0


def test_add_to_gold_unknown_post_is_404(client):
    assert client.post("/posts/9999/gold").status_code == 404


def test_add_to_gold_leaves_extraction_alone(client, db):
    post = make_post(db)
    ex = save_extraction(db, post)
    before = dict(ex.data)
    client.post(f"/posts/{post.id}/gold")
    db.refresh(ex)
    assert ex.data == before
    assert db.scalar(select(func.count()).select_from(Extraction)) == 1


# --- item page: edit and delete ---


def test_item_page_shows_json_and_note(client, db):
    item = make_item(db)
    item.note = "проверено"
    db.commit()
    r = client.get(f"/gold/{item.id}")
    assert r.status_code == 200
    assert "Прогноз цены нефти" in r.text
    assert "проверено" in r.text
    assert 'class="wide"' in r.text


def test_item_page_unknown_is_404(client):
    assert client.get("/gold/9999").status_code == 404


def test_item_page_escapes_json(client, db):
    item = make_item(db)
    item.data = {**item.data, "summary": "</textarea><script>alert(1)</script>"}
    db.commit()
    r = client.get(f"/gold/{item.id}")
    assert "<script>alert(1)" not in r.text


def test_item_save_valid_json(client, db):
    item = make_item(db)
    data = {**item.data, "summary": "Новый итог", "quote_ok": True}
    r = client.post(
        f"/gold/{item.id}",
        data={"data": json.dumps(data, ensure_ascii=False), "note": " заметка "},
    )
    assert r.status_code == 303 and r.headers["location"] == f"/gold/{item.id}?saved=1"
    db.refresh(item)
    assert item.data["summary"] == "Новый итог"
    assert "quote_ok" not in item.data
    assert item.note == "заметка"
    assert "Сохранено" in client.get(r.headers["location"]).text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("{не json", "Неверный JSON"),
        ('{"summary": 5, "claims": "x"}', ""),
    ],
)
def test_item_save_bad_json_is_400_and_keeps_input(client, db, raw, expected):
    item = make_item(db)
    before = dict(item.data)
    r = client.post(f"/gold/{item.id}", data={"data": raw, "note": "моя заметка"})
    assert r.status_code == 400
    assert 'class="status fail"' in r.text
    assert expected in r.text
    assert str(escape(raw)) in r.text
    assert "моя заметка" in r.text
    db.refresh(item)
    assert item.data == before and item.note is None


def test_item_save_long_note_is_400(client, db):
    item = make_item(db)
    r = client.post(f"/gold/{item.id}", data={"data": json.dumps(item.data), "note": "я" * 2001})
    assert r.status_code == 400 and "2000" in r.text


def test_item_save_unknown_is_404(client):
    assert client.post("/gold/9999", data={"data": "{}"}).status_code == 404


def test_item_delete_keeps_post_and_extraction(client, db):
    item = make_item(db)
    post_id = item.post_id
    r = client.post(f"/gold/{item.id}/delete")
    assert r.status_code == 303 and r.headers["location"] == "/gold"
    assert db.scalar(select(func.count()).select_from(GoldItem)) == 0
    assert db.get(Post, post_id) is not None
    assert db.scalar(select(func.count()).select_from(Extraction)) == 1
    assert client.post(f"/gold/{item.id}/delete").status_code == 404
