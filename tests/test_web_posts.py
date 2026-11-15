from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.config import Settings
from core.db.models import Channel, Extraction, Forecast, LlmUsage, Post, PromptSnapshot
from core.db.settings import set_setting
from core.extraction.build import prefix_hash
from core.extraction.run import ExtractionBatch, ExtractionItem, save_results
from core.llm_gateway import BudgetExceeded, LLMBadResponse, LLMError, LLMRejected, LLMResult
from core.prompts import sync_prompt_files
from tests.test_llm_registry import seed_model_id
from web.app import app
from web.deps import get_app_settings, get_llm, get_session

SETTINGS = Settings(
    database_url="postgresql://x/x", tg_api_id=1, tg_api_hash="h", tg_session_path="/nonexistent/s"
)
TEXT = "Аналитик считает, что нефть подорожает к весне до 100 долларов. Это точно."
QUOTE = "нефть подорожает к весне до 100 долларов"
SCALE = [{"level": 6, "hedges": "", "probability": 0.95}]


class FakeLLM:
    def __init__(self, *answers, cost=0.01):
        self.answers = list(answers)
        self.cost = cost
        self.calls = []

    def __call__(self, session, **kwargs):
        self.calls.append(kwargs)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return LLMResult(text="", data=answer, cost_usd=self.cost, model="fake-model")


@pytest.fixture
def client(db: Session, monkeypatch) -> Iterator[TestClient]:
    monkeypatch.setattr("web.templating.session_factory", lambda: nullcontext(db))
    app.dependency_overrides[get_session] = lambda: db
    app.dependency_overrides[get_app_settings] = lambda: SETTINGS
    yield TestClient(app, follow_redirects=False)
    app.dependency_overrides.clear()


def use_llm(llm) -> None:
    app.dependency_overrides[get_llm] = lambda: llm


def make_post(db: Session, status="done", text=TEXT) -> Post:
    channel = Channel(tg_id=9001, username="chan9", title="Канал", status="active")
    db.add(channel)
    db.flush()
    post = Post(
        channel_id=channel.id,
        tg_msg_id=1,
        date=datetime(2026, 11, 8, tzinfo=UTC),
        text=text,
        status=status,
    )
    db.add(post)
    db.commit()
    return post


def claim_data(post_id: int, quote_ok=True) -> dict:
    return {
        "post_id": post_id,
        "skip": False,
        "summary": "Прогноз цены нефти",
        "topics": ["energy_commodities"],
        "countries": ["RU", "EU"],
        "entities": ["ОПЕК+"],
        "claims": [
            {
                "id": "c1",
                "kind": "fact",
                "text": "Нефть дорожает",
                "quote": "нефть дорожает",
                "confidence": 3,
                "quote_ok": True,
            },
            {
                "id": "c2",
                "kind": "forecast",
                "text": "Нефть подорожает до 100",
                "quote": QUOTE,
                "confidence": 6,
                "forecast": {
                    "deadline_text": "к весне",
                    "deadline": "2027-05-31",
                    "criterion": "Brent выше 100",
                },
                "quote_ok": quote_ok,
            },
            {
                "id": "c3",
                "kind": "opinion",
                "text": "Выдуманное мнение",
                "quote": "такого в посте нет",
                "quote_ok": False,
            },
        ],
        "numbers": [
            {
                "metric": "цена Brent",
                "country": None,
                "value": 100.0,
                "unit": "USD",
                "quote": "100",
                "quote_ok": True,
            }
        ],
        "events": [
            {
                "who": "ОПЕК+",
                "action": "обсуждает квоты",
                "quote": "обсуждает квоты",
                "quote_ok": True,
            }
        ],
    }


def save_extraction(db: Session, post: Post, data: dict | None = None) -> Extraction:
    set_setting(db, "confidence_scale", SCALE)
    batch = ExtractionBatch(
        prompt_id=None,
        prefix="PREFIX",
        snapshot_hash=prefix_hash("PREFIX"),
        model="fake-model",
        cost_usd=0.0007,
        items=[
            ExtractionItem(
                post_id=post.id,
                data=data or claim_data(post.id),
                quote_ok_share=0.67,
                skip=False,
                cost_usd=0.0007,
            )
        ],
    )
    (extraction,) = save_results(db, batch)
    db.commit()
    return extraction


def with_prompt(db: Session) -> None:
    sync_prompt_files(db)
    db.commit()


def test_block_shows_extraction_data(client, db):
    post = make_post(db)
    save_extraction(db, post)

    r = client.get(f"/posts/{post.id}/extraction")

    assert r.status_code == 200
    html = r.text
    assert "Прогноз цены нефти" in html
    assert "energy_commodities" in html and "RU, EU" in html
    assert "Нефть дорожает" in html and "факт" in html
    assert html.count("цитата не найдена") == 1  # only the claim c3
    assert "Выдуманное мнение" in html
    # forecast: deadline, probability from the forecasts table
    assert "к весне" in html and "95%" in html and "Brent выше 100" in html
    assert "цена Brent" in html and "USD" in html
    assert "обсуждает квоты" in html
    assert prefix_hash("PREFIX")[:8] in html and prefix_hash("PREFIX")[:9] not in html
    assert "$0.0007" in html and "67%" in html
    # buttons and the price estimate in the caption (fallback 0.0005 $ per post)
    assert f'hx-post="/posts/{post.id}/review"' in html
    assert "Извлечь заново (≈ $0.0005)" in html


def test_block_shows_origin_and_condition_of_v3_data(client, db):
    post = make_post(db)
    data = claim_data(post.id)
    data["claims"][0]["origin"] = "anonymous_source"
    data["claims"][1]["origin"] = "own"
    data["claims"][1]["forecast"]["condition"] = "если ОПЕК+ сократит добычу"
    data["claims"][2]["origin"] = "new_unknown_origin"
    save_extraction(db, post, data)

    r = client.get(f"/posts/{post.id}/extraction")

    assert r.status_code == 200
    html = r.text
    assert "анонимный источник" in html
    assert "условие: если ОПЕК+ сократит добычу" in html
    assert "источник: автор" in html
    assert "источник: new_unknown_origin" in html


def test_block_without_v3_fields_has_no_origin_and_condition(client, db):
    post = make_post(db)
    save_extraction(db, post)

    r = client.get(f"/posts/{post.id}/extraction")

    assert r.status_code == 200
    assert "(источник:" not in r.text
    assert "условие:" not in r.text


def test_block_forecast_without_found_quote_has_no_probability(client, db):
    post = make_post(db)
    save_extraction(db, post, claim_data(post.id, quote_ok=False))

    html = client.get(f"/posts/{post.id}/extraction").text

    assert "95%" not in html
    assert html.count("цитата не найдена") == 2


def test_block_estimate_uses_usage_history(client, db):
    post = make_post(db)
    db.add(
        LlmUsage(
            purpose="extraction",
            priority="daily",
            model="m",
            model_id=seed_model_id(db),
            input_tokens=1,
            cached_tokens=0,
            output_tokens=1,
            cost_usd=0.04,
            items=10,
            ok=True,
        )
    )
    db.commit()

    html = client.get(f"/posts/{post.id}/extraction").text

    assert "Извлечь заново (≈ $0.0040)" in html


@pytest.mark.parametrize(
    "status, hint, button",
    [
        ("new", "ждёт воркера", False),
        ("error", "не удалось", True),
        ("skipped", "предфильтр", True),
    ],
)
def test_block_without_extraction(client, db, status, hint, button):
    post = make_post(db, status=status)

    html = client.get(f"/posts/{post.id}/extraction").text

    assert "Извлечения нет" in html and hint in html
    assert ("Извлечь заново" in html) is button


def test_block_post_not_found(client):
    assert client.get("/posts/9999/extraction").status_code == 404
    assert client.post("/posts/9999/review", data={"review": "ok"}).status_code == 404
    assert client.post("/posts/9999/reextract").status_code == 404


def test_review_ok_and_wrong(client, db):
    post = make_post(db)
    ex = save_extraction(db, post)

    r = client.post(f"/posts/{post.id}/review", data={"review": "wrong", "comment": " мимо "})
    assert r.status_code == 200
    db.refresh(ex)
    assert (ex.review, ex.review_note) == ("wrong", "мимо")
    assert "мимо" in r.text

    r = client.post(f"/posts/{post.id}/review", data={"review": "ok", "comment": "x"})
    assert r.status_code == 200
    db.refresh(ex)
    assert (ex.review, ex.review_note) == ("ok", None)


def test_review_applies_to_current_extraction_only(client, db):
    post = make_post(db)
    old = save_extraction(db, post)
    new = save_extraction(db, post)  # the old one becomes not current
    db.refresh(old)
    assert not old.is_current and new.is_current

    client.post(f"/posts/{post.id}/review", data={"review": "ok"})

    db.refresh(old)
    db.refresh(new)
    assert new.review == "ok" and old.review is None


def test_review_validation(client, db):
    post = make_post(db)
    ex = save_extraction(db, post)

    r = client.post(f"/posts/{post.id}/review", data={"review": "maybe"})
    assert r.status_code == 400 and "Неизвестная отметка" in r.text

    r = client.post(f"/posts/{post.id}/review", data={"review": "wrong", "comment": "я" * 1001})
    assert r.status_code == 400 and "1000" in r.text

    db.refresh(ex)
    assert ex.review is None


def test_review_without_extraction_is_404(client, db):
    post = make_post(db, status="error")
    assert client.post(f"/posts/{post.id}/review", data={"review": "ok"}).status_code == 404


def test_reextract_creates_new_current_extraction(client, db):
    post = make_post(db)
    old = save_extraction(db, post)
    answer = {
        "posts": [
            {
                "post_id": post.id,
                "summary": "Новый итог",
                "claims": [
                    {
                        "id": "c1",
                        "kind": "forecast",
                        "text": "Нефть подорожает",
                        "quote": QUOTE,
                        "confidence": 6,
                        "forecast": {"deadline_text": "к весне"},
                    }
                ],
            }
        ]
    }
    llm = FakeLLM(answer)
    use_llm(llm)
    with_prompt(db)

    r = client.post(f"/posts/{post.id}/reextract")

    assert r.status_code == 200
    assert "Новый итог" in r.text and "Пост извлечён заново" in r.text
    assert llm.calls[0]["priority"] == "daily" and llm.calls[0]["purpose"] == "extraction"
    db.refresh(old)
    assert old.is_current is False
    current = db.scalars(
        select(Extraction).where(Extraction.post_id == post.id, Extraction.is_current)
    ).all()
    assert len(current) == 1 and current[0].id != old.id
    assert current[0].data["summary"] == "Новый итог"
    assert current[0].cost_usd == pytest.approx(0.01)
    assert db.scalar(select(func.count()).select_from(Extraction)) == 2
    # forecasts of the old extraction stay; the new one has its own with a probability
    new_forecast = db.scalar(select(Forecast).where(Forecast.extraction_id == current[0].id))
    assert new_forecast.probability == pytest.approx(0.95)
    assert db.scalar(select(func.count()).select_from(PromptSnapshot)) == 2
    db.refresh(post)
    assert post.status == "done"


def test_reextract_error_status_post_becomes_done(client, db):
    post = make_post(db, status="error")
    use_llm(FakeLLM({"posts": [{"post_id": post.id, "summary": "итог"}]}))
    with_prompt(db)

    r = client.post(f"/posts/{post.id}/reextract")

    assert r.status_code == 200
    db.refresh(post)
    assert post.status == "done"


@pytest.mark.parametrize(
    "error, text",
    [
        (BudgetExceeded("limit"), "лимит"),
        (LLMError("boom"), "Ошибка обращения к LLM"),
        (LLMBadResponse("not json"), "дважды"),
    ],
)
def test_reextract_llm_errors_show_message_and_keep_data(client, db, error, text):
    post = make_post(db)
    old = save_extraction(db, post)
    use_llm(FakeLLM(error, error))
    with_prompt(db)

    r = client.post(f"/posts/{post.id}/reextract")

    assert r.status_code == 400
    assert text in r.text
    db.refresh(old)
    assert old.is_current is True
    assert db.scalar(select(func.count()).select_from(Extraction)) == 1


def test_reextract_rejected_by_api_marks_post_error(client, db):
    post = make_post(db)
    old = save_extraction(db, post)
    use_llm(FakeLLM(LLMRejected("Запрос отклонён DeepSeek (HTTP 400): bad content")))
    with_prompt(db)

    r = client.post(f"/posts/{post.id}/reextract")

    assert r.status_code == 400
    assert "Запрос отклонён DeepSeek (HTTP 400): bad content" in r.text
    db.refresh(post)
    db.refresh(old)
    assert post.status == "error"
    assert post.error == "Запрос отклонён DeepSeek (HTTP 400): bad content"
    assert old.is_current is True  # the saved extraction is kept
    assert db.scalar(select(func.count()).select_from(Extraction)) == 1
    # the block shows the reason on the next view as well
    assert "bad content" in client.get(f"/posts/{post.id}/extraction").text


def test_reextract_post_not_returned_marks_post_error(client, db):
    post = make_post(db)
    forgot = {"posts": []}
    llm = FakeLLM(forgot, forgot)  # the answer and the re-ask both miss the post
    use_llm(llm)
    with_prompt(db)

    r = client.post(f"/posts/{post.id}/reextract")

    assert r.status_code == 400
    assert "Модель не вернула результат по посту" in r.text
    assert len(llm.calls) == 2
    db.refresh(post)
    assert post.status == "error" and post.error == "Модель не вернула результат по посту"
    assert db.scalar(select(func.count()).select_from(Extraction)) == 0


def test_block_shows_warnings_of_the_check(client, db):
    post = make_post(db)
    data = claim_data(post.id) | {
        "warnings": ['тема "x" не из списка — отброшена', "у прогноза c2 не было уверенности"]
    }
    save_extraction(db, post, data)

    html = client.get(f"/posts/{post.id}/extraction").text

    assert "Отброшено при проверке" in html
    assert "тема &#34;x&#34; не из списка — отброшена" in html
    assert "у прогноза c2 не было уверенности" in html


def test_block_without_warnings_has_no_warnings_list(client, db):
    post = make_post(db)
    save_extraction(db, post)

    assert "Отброшено при проверке" not in client.get(f"/posts/{post.id}/extraction").text


def test_reextract_without_active_prompt(client, db):
    post = make_post(db)
    llm = FakeLLM()
    use_llm(llm)

    r = client.post(f"/posts/{post.id}/reextract")

    assert r.status_code == 400 and "промпта" in r.text
    assert llm.calls == []


def test_feed_has_extraction_link_only_for_processed_posts(client, db):
    done = make_post(db)
    channel_id = done.channel_id
    for n, status in enumerate(("skipped", "new", "error"), start=2):
        db.add(
            Post(
                channel_id=channel_id,
                tg_msg_id=n,
                date=datetime(2026, 11, 8, n, tzinfo=UTC),
                text=f"post {n}",
                status=status,
            )
        )
    db.commit()
    ids = {p.status: p.id for p in db.scalars(select(Post))}

    html = client.get(f"/channels/{channel_id}/posts").text

    assert f'hx-get="/posts/{ids["done"]}/extraction"' in html
    assert f'hx-get="/posts/{ids["skipped"]}/extraction"' in html
    assert f'hx-get="/posts/{ids["new"]}/extraction"' not in html
    assert f'hx-get="/posts/{ids["error"]}/extraction"' not in html
    assert f'id="extraction-{ids["done"]}"' in html
