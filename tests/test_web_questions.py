from collections.abc import Iterator
from contextlib import nullcontext
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from core.config import Settings
from core.forecasts import local_today
from core.questions.store import create_question
from tests.test_forecasts import make_channel
from tests.test_questions_stats import position
from web.app import app
from web.deps import get_app_settings, get_session
from web.routes.questions import QUESTIONS_PAGE_SIZE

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


def make_question(db, text, deadline, probabilities, outcome=None):
    """A question with one own position per probability (new channels)."""
    q = create_question(db, text, deadline=deadline)
    q.outcome = outcome
    base = db.info.setdefault("channel_n", 0)
    for i, p in enumerate(probabilities, start=1):
        position(db, make_channel(db, base + i), 1, q, p)
    db.info["channel_n"] = base + len(probabilities)
    db.flush()
    return q


def seeded(db):
    today = local_today()
    return {
        "open": make_question(db, "Откроется", today + timedelta(days=30), [0.5]),
        "due": make_question(db, "Просрочено", today - timedelta(days=30), [0.5]),
        "resolved": make_question(db, "Закрыто", today - timedelta(days=60), [0.5], "yes"),
    }


def test_empty_list_renders_hint(client):
    response = client.get("/questions")
    assert response.status_code == 200
    assert "Вопросов пока нет" in response.text


def test_list_shows_columns_and_links(client, db):
    q = make_question(db, "Будет ли рост?", date(2030, 1, 15), [0.2, 0.6])
    text = client.get("/questions").text
    assert f'href="/questions/{q.id}"' in text
    assert "Будет ли рост?" in text
    assert "15.01.2030" in text
    assert "ждёт срока" in text
    assert "40%" in text  # consensus
    assert "20 п.п." in text  # spread
    assert "не задана: 2" in text


def test_sides_are_shown(client, db):
    q = create_question(db, "Вопрос", deadline=date(2030, 1, 1))
    channel = make_channel(db, 1)
    channel.side_code = "east"
    position(db, channel, 1, q, 0.7)
    text = client.get("/questions").text
    assert "east: 1 · 70%" in text


def test_status_filters(client, db):
    seeded(db)
    assert "Откроется" in client.get("/questions").text
    for status, shown in (("open", "Откроется"), ("due", "Просрочено"), ("resolved", "Закрыто")):
        text = client.get(f"/questions?status={status}").text
        assert shown in text
        assert sum(t in text for t in ("Откроется", "Просрочено", "Закрыто")) == 1
    resolved = client.get("/questions?status=resolved").text
    assert "проверен: сбылся" in resolved


def test_unknown_status_and_sort_are_400(client):
    assert client.get("/questions?status=bogus").status_code == 400
    assert client.get("/questions?sort=bogus").status_code == 400


def test_disputed_sort(client, db):
    today = local_today()
    make_question(db, "Спокойный", today + timedelta(days=1), [0.5, 0.5])
    make_question(db, "Спорный", today + timedelta(days=2), [0.1, 0.9])
    default = client.get("/questions").text
    disputed = client.get("/questions?sort=disputed").text
    assert default.index("Спокойный") < default.index("Спорный")
    assert disputed.index("Спорный") < disputed.index("Спокойный")
    assert "sort=disputed" in default  # the link to switch the sort
    assert "<strong>самые спорные</strong>" in disputed


def test_merged_questions_are_hidden(client, db):
    q = make_question(db, "Слитый вопрос", None, [0.5])
    target = create_question(db, "Целевой")
    q.merged_into_id = target.id
    db.flush()
    assert "Слитый вопрос" not in client.get("/questions").text


@pytest.mark.parametrize("sort", ["deadline", "disputed"])
def test_list_is_paged_by_50(client, db, sort):
    today = local_today()
    for i in range(QUESTIONS_PAGE_SIZE + 1):
        make_question(db, f"Вопрос {i:03d}", today + timedelta(days=i + 1), [0.5])
    first = client.get(f"/questions?sort={sort}").text
    second = client.get(f"/questions?sort={sort}&page=2").text
    assert first.count('href="/questions/') == QUESTIONS_PAGE_SIZE
    assert second.count('href="/questions/') == 1
    assert "Вопрос 050" in second
    assert "page=2" in first
    assert "дальше →" in first and "← назад" in second


@pytest.mark.parametrize("page", ["0", "-1", "10001", str(10**20)])
def test_page_out_of_range_is_422(client, page):
    assert client.get(f"/questions?page={page}").status_code == 422


# --- the page of one question and its actions -------------------------------------------------


def test_unknown_question_is_404(client):
    assert client.get("/questions/999999").status_code == 404


def test_edges_path_is_not_taken_as_an_id(client):
    # `/questions/{id}` takes integers only, so `/questions/edges` stays free for its own route.
    assert client.get("/questions/edges").status_code == 404


def test_page_shows_question_and_positions_by_channel_and_date(client, db):
    q = create_question(db, "Будет ли рост?", "Рост выше 2%", date(2030, 1, 15))
    channel = make_channel(db, 1)
    first = position(db, channel, 1, q, 0.2, days_ago=5, text="Первая оценка")
    position(db, channel, 2, q, 0.7, polarity="opposite", days_ago=1, text="Новая оценка")
    text = client.get(f"/questions/{q.id}").text
    assert "Будет ли рост?" in text
    assert "Рост выше 2%" in text
    assert "15.01.2030" in text
    assert text.index("Первая оценка") < text.index("Новая оценка")
    assert "20%" in text and "70%" in text
    assert "30%" in text  # 1 - 0.7 for the opposite polarity
    assert "противоположна" in text and "совпадает" in text
    assert f'action="/questions/{q.id}/outcome"' in text
    assert f'action="/questions/{q.id}/merge"' in text
    assert f'action="/forecasts/{first.id}/unlink"' in text


def test_page_without_forecasts(client, db):
    q = create_question(db, "Пустой вопрос")
    text = client.get(f"/questions/{q.id}").text
    assert "К вопросу не привязано ни одного прогноза" in text


def test_merged_question_links_to_target_and_has_no_actions(client, db):
    source = create_question(db, "Старый вопрос")
    target = create_question(db, "Целевой вопрос")
    source.merged_into_id = target.id
    db.flush()
    text = client.get(f"/questions/{source.id}").text
    assert f'href="/questions/{target.id}"' in text
    assert "Вопрос слит с другим" in text
    assert "/outcome" not in text and "/merge" not in text


def test_set_outcome_goes_to_all_forecasts_with_polarity(client, db):
    q = create_question(db, "Вопрос")
    same = position(db, make_channel(db, 1), 1, q, 0.8)
    opposite = position(db, make_channel(db, 2), 1, q, 0.3, polarity="opposite")
    db.commit()
    response = client.post(f"/questions/{q.id}/outcome", data={"outcome": "yes"})
    assert response.status_code == 303
    assert response.headers["location"] == f"/questions/{q.id}"
    db.expire_all()
    assert q.outcome == "yes" and q.resolved_at is not None
    assert same.outcome == "yes"
    assert opposite.outcome == "no"
    text = client.get(f"/questions/{q.id}").text
    assert "сбылся" in text
    assert "Сбросить исход" in text


def test_clear_outcome_clears_forecasts(client, db):
    q = create_question(db, "Вопрос")
    forecast = position(db, make_channel(db, 1), 1, q, 0.8)
    db.commit()
    client.post(f"/questions/{q.id}/outcome", data={"outcome": "no"})
    client.post(f"/questions/{q.id}/outcome", data={"outcome": "none"})
    db.expire_all()
    assert q.outcome is None and q.resolved_at is None
    assert forecast.outcome is None


def test_outcome_htmx_redirects(client, db):
    q = create_question(db, "Вопрос")
    db.commit()
    response = client.post(
        f"/questions/{q.id}/outcome", data={"outcome": "void"}, headers={"HX-Request": "true"}
    )
    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == f"/questions/{q.id}"


def test_bad_outcome_is_400_and_nothing_changes(client, db):
    q = create_question(db, "Вопрос")
    forecast = position(db, make_channel(db, 1), 1, q, 0.8)
    db.commit()
    for headers in ({}, {"HX-Request": "true"}):
        response = client.post(
            f"/questions/{q.id}/outcome", data={"outcome": "maybe"}, headers=headers
        )
        assert response.status_code == 400
        assert "Исход вопроса" in response.text
    db.expire_all()
    assert q.outcome is None and forecast.outcome is None


def test_outcome_of_merged_or_unknown_question_is_rejected(client, db):
    source = create_question(db, "Старый")
    target = create_question(db, "Целевой")
    source.merged_into_id = target.id
    db.commit()
    yes = {"outcome": "yes"}
    assert client.post(f"/questions/{source.id}/outcome", data=yes).status_code == 400
    assert client.post("/questions/999999/outcome", data=yes).status_code == 404


def test_relink_inherits_outcome_of_the_question(client, db):
    old = create_question(db, "Старый вопрос")
    new = create_question(db, "Новый вопрос")
    forecast = position(db, make_channel(db, 1), 1, old, 0.8)
    new.outcome = "yes"
    db.commit()
    response = client.post(
        f"/forecasts/{forecast.id}/question", data={"question_id": new.id, "polarity": "opposite"}
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/questions/{new.id}"
    db.expire_all()
    assert forecast.question_id == new.id and forecast.polarity == "opposite"
    assert forecast.outcome == "no"  # yes of the question, opposite polarity


def test_relink_passes_own_outcome_to_the_question(client, db):
    old = create_question(db, "Старый вопрос")
    new = create_question(db, "Новый вопрос")
    forecast = position(db, make_channel(db, 1), 1, old, 0.8)
    forecast.outcome = "yes"
    db.commit()
    client.post(
        f"/forecasts/{forecast.id}/question", data={"question_id": new.id, "polarity": "same"}
    )
    db.expire_all()
    assert new.outcome == "yes"


def test_relink_errors_are_400_and_nothing_changes(client, db):
    old = create_question(db, "Старый вопрос")
    merged = create_question(db, "Слитый")
    target = create_question(db, "Целевой")
    merged.merged_into_id = target.id
    forecast = position(db, make_channel(db, 1), 1, old, 0.8)
    db.commit()
    cases = (
        {"question_id": 999999, "polarity": "same"},  # unknown question
        {"question_id": merged.id, "polarity": "same"},  # merged question
        {"question_id": target.id, "polarity": "sideways"},  # unknown polarity
    )
    for data in cases:
        assert client.post(f"/forecasts/{forecast.id}/question", data=data).status_code == 400
    db.expire_all()
    assert forecast.question_id == old.id and forecast.polarity == "same"
    assert client.post("/forecasts/999999/question", data=cases[1]).status_code == 404


def test_unlink_keeps_the_outcome(client, db):
    q = create_question(db, "Вопрос")
    forecast = position(db, make_channel(db, 1), 1, q, 0.8)
    db.commit()
    client.post(f"/questions/{q.id}/outcome", data={"outcome": "yes"})
    response = client.post(f"/forecasts/{forecast.id}/unlink")
    assert response.status_code == 303
    assert response.headers["location"] == f"/questions/{q.id}"
    db.expire_all()
    assert forecast.question_id is None and forecast.polarity is None
    assert forecast.outcome == "yes"
    assert q.outcome == "yes"


def test_unlink_of_unlinked_forecast_is_400(client, db):
    q = create_question(db, "Вопрос")
    forecast = position(db, make_channel(db, 1), 1, q, 0.8)
    forecast.question_id = None
    forecast.polarity = None
    db.commit()
    assert client.post(f"/forecasts/{forecast.id}/unlink").status_code == 400
    assert client.post("/forecasts/999999/unlink").status_code == 404


def test_merge_moves_forecasts_and_hides_source(client, db):
    source = create_question(db, "Дубль")
    target = create_question(db, "Основной")
    moved = position(db, make_channel(db, 1), 1, source, 0.4)
    kept = position(db, make_channel(db, 2), 1, target, 0.6)
    source.outcome = "yes"
    db.commit()
    response = client.post(f"/questions/{source.id}/merge", data={"target_id": target.id})
    assert response.status_code == 303
    assert response.headers["location"] == f"/questions/{target.id}"
    db.expire_all()
    assert source.merged_into_id == target.id
    assert moved.question_id == target.id and kept.question_id == target.id
    assert target.outcome == "yes"
    assert moved.outcome == "yes" and kept.outcome == "yes"
    assert f'href="/questions/{target.id}"' in client.get(f"/questions/{source.id}").text
    assert "Дубль" not in client.get("/questions").text


def test_merge_with_different_outcomes_is_400_and_nothing_changes(client, db):
    source = create_question(db, "Дубль")
    target = create_question(db, "Основной")
    moved = position(db, make_channel(db, 1), 1, source, 0.4)
    source.outcome, target.outcome = "yes", "no"
    db.commit()
    for headers in ({}, {"HX-Request": "true"}):
        response = client.post(
            f"/questions/{source.id}/merge", data={"target_id": target.id}, headers=headers
        )
        assert response.status_code == 400
        assert "Исходы вопросов расходятся" in response.text
    db.expire_all()
    assert source.merged_into_id is None
    assert moved.question_id == source.id
    assert (source.outcome, target.outcome) == ("yes", "no")


def test_merge_errors(client, db):
    q = create_question(db, "Вопрос")
    db.commit()
    assert client.post(f"/questions/{q.id}/merge", data={"target_id": q.id}).status_code == 400
    assert client.post(f"/questions/{q.id}/merge", data={"target_id": 999999}).status_code == 400
    assert client.post("/questions/999999/merge", data={"target_id": q.id}).status_code == 404
    assert client.post(f"/questions/{q.id}/merge", data={}).status_code == 422
    db.expire_all()
    assert q.merged_into_id is None
