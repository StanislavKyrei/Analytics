import json
import re
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from core.config import Settings
from core.db.models import Post, QuestionEdge
from core.forecasts import local_today
from core.questions.graph import add_edge, confirm_edge, reject_edge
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
    assert first.count('<td class="text"><a href="/questions/') == QUESTIONS_PAGE_SIZE
    assert second.count('<td class="text"><a href="/questions/') == 1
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
    # `/questions/{id}` takes integers only, so `/questions/edges` is a page of its own.
    response = client.get("/questions/edges")
    assert response.status_code == 200
    assert "Предложенные связи" in response.text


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


def implies_pair(db, confirm=True, tg_id=1):
    a = create_question(db, "Вопрос А")
    b = create_question(db, "Вопрос Б")
    forecast = position(db, make_channel(db, tg_id), 1, b, 0.7)
    edge = add_edge(db, a.id, b.id, "implies")
    if confirm:
        confirm_edge(db, edge)
    db.commit()
    return a, b, forecast


def test_outcome_does_not_apply_consequences_by_itself(client, db):
    a, b, forecast = implies_pair(db)
    client.post(f"/questions/{a.id}/outcome", data={"outcome": "yes"})
    db.expire_all()
    assert b.outcome is None and forecast.outcome is None
    text = client.get(f"/questions/{a.id}").text
    assert "Следствия" in text
    assert f'action="/questions/{a.id}/consequence"' in text
    assert f'name="target_id" value="{b.id}"' in text


def test_page_without_consequences_has_no_block(client, db):
    a, b, _ = implies_pair(db, confirm=False)  # suggested edge: no consequence
    client.post(f"/questions/{a.id}/outcome", data={"outcome": "yes"})
    assert "Следствия" not in client.get(f"/questions/{a.id}").text
    c = create_question(db, "Без связей")
    db.commit()
    assert "Следствия" not in client.get(f"/questions/{c.id}").text


def test_apply_consequence_sets_outcome_of_target_and_is_not_offered_again(client, db):
    a, b, forecast = implies_pair(db)
    client.post(f"/questions/{a.id}/outcome", data={"outcome": "yes"})
    response = client.post(
        f"/questions/{a.id}/consequence", data={"target_id": b.id, "outcome": "yes"}
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/questions/{a.id}"
    db.expire_all()
    assert b.outcome == "yes" and forecast.outcome == "yes"
    assert "Следствия" not in client.get(f"/questions/{a.id}").text


def test_apply_consequence_htmx_redirects(client, db):
    a, b, _ = implies_pair(db)
    client.post(f"/questions/{a.id}/outcome", data={"outcome": "yes"})
    response = client.post(
        f"/questions/{a.id}/consequence",
        data={"target_id": b.id, "outcome": "yes"},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == f"/questions/{a.id}"


def test_apply_consequence_that_does_not_follow_is_400_and_nothing_changes(client, db):
    a, b, forecast = implies_pair(db)
    client.post(f"/questions/{a.id}/outcome", data={"outcome": "yes"})
    wrong = [
        {"target_id": b.id, "outcome": "no"},  # the opposite of what follows
        {"target_id": b.id, "outcome": "void"},
        {"target_id": a.id, "outcome": "yes"},  # not a target
        {"target_id": 999999, "outcome": "yes"},
    ]
    for data in wrong:
        for headers in ({}, {"HX-Request": "true"}):
            response = client.post(f"/questions/{a.id}/consequence", data=data, headers=headers)
            assert response.status_code == 400
    db.expire_all()
    assert b.outcome is None and forecast.outcome is None


def test_apply_consequence_for_unconfirmed_edge_or_open_source_is_400(client, db):
    a, b, _ = implies_pair(db, confirm=False)
    client.post(f"/questions/{a.id}/outcome", data={"outcome": "yes"})
    data = {"target_id": b.id, "outcome": "yes"}
    assert client.post(f"/questions/{a.id}/consequence", data=data).status_code == 400
    a2, b2, _ = implies_pair(db, tg_id=2)  # confirmed, but the source has no outcome
    data2 = {"target_id": b2.id, "outcome": "yes"}
    assert client.post(f"/questions/{a2.id}/consequence", data=data2).status_code == 400
    assert client.post("/questions/999999/consequence", data=data).status_code == 404
    db.expire_all()
    assert b.outcome is None and b2.outcome is None


def condition_pair(db):
    cond = create_question(db, "Условие")
    q = create_question(db, "Прогноз при условии")
    channel = make_channel(db, 1)
    forecast = position(db, channel, 1, q, 0.6, condition="если условие")
    add_edge(db, cond.id, q.id, "condition", channel_id=channel.id, post_id=forecast.post_id)
    db.commit()
    return cond, q, forecast


def test_condition_void_is_offered_and_applied_one_by_one(client, db):
    cond, q, forecast = condition_pair(db)
    client.post(f"/questions/{cond.id}/outcome", data={"outcome": "no"})
    db.expire_all()
    assert forecast.outcome is None and not forecast.condition_void  # nothing automatic
    text = client.get(f"/questions/{cond.id}").text
    assert f'action="/forecasts/{forecast.id}/condition-void"' in text
    response = client.post(f"/forecasts/{forecast.id}/condition-void")
    assert response.status_code == 303
    assert response.headers["location"] == f"/questions/{cond.id}"
    db.expire_all()
    assert forecast.condition_void is True and forecast.outcome == "void"
    assert forecast.resolved_at is not None
    assert "/condition-void" not in client.get(f"/questions/{cond.id}").text
    client.post(f"/questions/{q.id}/outcome", data={"outcome": "yes"})
    db.expire_all()
    assert forecast.outcome == "void"


def test_condition_void_without_offer_is_400_and_nothing_changes(client, db):
    cond, q, forecast = condition_pair(db)
    client.post(f"/questions/{cond.id}/outcome", data={"outcome": "yes"})  # condition came true
    for headers in ({}, {"HX-Request": "true"}):
        response = client.post(f"/forecasts/{forecast.id}/condition-void", headers=headers)
        assert response.status_code == 400
    db.expire_all()
    assert forecast.condition_void is False and forecast.outcome is None
    assert client.post("/forecasts/999999/condition-void").status_code == 404


# --- suggested edges page ---


def suggested(db, kind="implies", texts=("Вопрос А", "Вопрос Б")):
    a = create_question(db, texts[0])
    b = create_question(db, texts[1])
    edge = add_edge(db, a.id, b.id, kind)
    db.commit()
    return a, b, edge


def all_edges(db):
    db.expire_all()
    return list(db.query(QuestionEdge).order_by(QuestionEdge.id))


def test_questions_list_links_to_edges_page(client, db):
    assert 'href="/questions/edges"' in client.get("/questions").text
    seeded(db)
    assert 'href="/questions/edges"' in client.get("/questions").text


def test_edges_page_empty(client):
    response = client.get("/questions/edges")
    assert response.status_code == 200
    assert "Предложенных связей нет" in response.text
    assert 'action="/questions/edges"' in response.text  # the manual form is always there


def test_edges_page_lists_only_suggested_with_texts_and_buttons(client, db):
    a, b, edge = suggested(db, "excludes", ("Нефть вырастет", "Нефть упадёт"))
    _, _, done = suggested(db, "refines", ("Решённая А", "Решённая Б"))
    reject_edge(db, done)
    db.commit()
    text = client.get("/questions/edges").text
    assert "Нефть вырастет" in text and "Нефть упадёт" in text
    assert f'href="/questions/{a.id}"' in text and f'href="/questions/{b.id}"' in text
    assert "исключает" in text
    assert f'action="/questions/edges/{edge.id}/confirm"' in text
    assert f'action="/questions/edges/{edge.id}/reject"' in text
    assert "Решённая А" not in text and f"/questions/edges/{done.id}/" not in text


def test_edges_page_is_paged_by_50(client, db):
    questions = [create_question(db, f"Вопрос {i}") for i in range(52)]
    for i in range(51):
        add_edge(db, questions[i].id, questions[i + 1].id, "refines")
    db.commit()
    first = client.get("/questions/edges")
    assert first.text.count('action="/questions/edges/') == 100  # 50 edges, two forms each
    assert 'href="/questions/edges?page=2"' in first.text
    second = client.get("/questions/edges?page=2")
    assert second.text.count('action="/questions/edges/') == 2
    assert "дальше" not in second.text and 'href="/questions/edges"' in second.text


@pytest.mark.parametrize("page", ["0", str(10**20)])
def test_edges_page_out_of_range_is_422(client, page):
    assert client.get(f"/questions/edges?page={page}").status_code == 422


def test_confirm_edge_sets_status_and_redirects_to_the_page(client, db):
    a, b, edge = suggested(db)
    response = client.post(f"/questions/edges/{edge.id}/confirm", data={"page": "2"})
    assert response.status_code == 303
    assert response.headers["location"] == "/questions/edges?page=2"
    db.expire_all()
    assert edge.status == "confirmed" and edge.decided_at is not None
    assert "Вопрос А" not in client.get("/questions/edges").text


def test_confirm_edge_htmx_redirects(client, db):
    a, b, edge = suggested(db)
    response = client.post(f"/questions/edges/{edge.id}/confirm", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == "/questions/edges"


def test_reject_edge_sets_status_and_does_not_come_back(client, db):
    a, b, edge = suggested(db, "refines")
    assert client.post(f"/questions/edges/{edge.id}/reject").status_code == 303
    db.expire_all()
    assert edge.status == "rejected" and edge.decided_at is not None
    assert add_edge(db, a.id, b.id, "refines") is None  # a rejected edge is not brought back


def test_decided_edge_cannot_be_decided_again(client, db):
    a, b, edge = suggested(db)
    client.post(f"/questions/edges/{edge.id}/reject")
    for action in ("confirm", "reject"):
        for headers in ({}, {"HX-Request": "true"}):
            response = client.post(f"/questions/edges/{edge.id}/{action}", headers=headers)
            assert response.status_code == 400
            assert "уже обработано" in response.text
    db.expire_all()
    assert edge.status == "rejected"


def test_unknown_edge_is_404(client):
    assert client.post("/questions/edges/999999/confirm").status_code == 404
    assert client.post("/questions/edges/999999/reject").status_code == 404


def test_confirm_implies_cycle_is_400_and_edge_is_unchanged(client, db):
    a, b, first = suggested(db)
    confirm_edge(db, first)
    back = add_edge(db, b.id, a.id, "implies")
    db.commit()
    for headers in ({}, {"HX-Request": "true"}):
        response = client.post(f"/questions/edges/{back.id}/confirm", headers=headers)
        assert response.status_code == 400
        assert "цикл" in response.text
    db.expire_all()
    assert back.status == "suggested" and back.decided_at is None
    assert first.status == "confirmed"


def test_manual_edge_is_confirmed_at_once(client, db):
    a = create_question(db, "Вопрос А")
    b = create_question(db, "Вопрос Б")
    db.commit()
    response = client.post(
        "/questions/edges", data={"from_id": a.id, "to_id": b.id, "kind": "implies"}
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/questions/edges"
    (edge,) = all_edges(db)
    assert (edge.from_id, edge.to_id, edge.kind) == (a.id, b.id, "implies")
    assert edge.status == "confirmed" and edge.decided_at is not None
    assert edge.post_id is None and edge.channel_id is None


def test_manual_edge_htmx_redirects(client, db):
    a = create_question(db, "Вопрос А")
    b = create_question(db, "Вопрос Б")
    db.commit()
    response = client.post(
        "/questions/edges",
        data={"from_id": a.id, "to_id": b.id, "kind": "excludes"},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == "/questions/edges"


def test_manual_implies_cycle_is_400_and_nothing_is_saved(client, db):
    a, b, first = suggested(db)
    confirm_edge(db, first)
    db.commit()
    for headers in ({}, {"HX-Request": "true"}):
        response = client.post(
            "/questions/edges",
            data={"from_id": b.id, "to_id": a.id, "kind": "implies"},
            headers=headers,
        )
        assert response.status_code == 400
        assert "цикл" in response.text
    edges = all_edges(db)
    assert [(e.from_id, e.to_id) for e in edges] == [(a.id, b.id)]  # no leftover edge


def test_manual_edge_errors_are_400_and_nothing_is_saved(client, db):
    a, b, existing = suggested(db, "refines")
    merged = create_question(db, "Слитый")
    merged.merged_into_id = a.id
    db.commit()
    cases = [
        {"from_id": a.id, "to_id": a.id, "kind": "implies"},  # a loop
        {"from_id": a.id, "to_id": 999999, "kind": "implies"},  # unknown question
        {"from_id": merged.id, "to_id": b.id, "kind": "implies"},  # merged question
        {"from_id": a.id, "to_id": b.id, "kind": "refines"},  # already there (suggested)
        {"from_id": a.id, "to_id": b.id, "kind": "condition"},  # author kinds come from posts
        {"from_id": a.id, "to_id": b.id, "kind": "cause"},
        {"from_id": a.id, "to_id": b.id, "kind": "nonsense"},
    ]
    for data in cases:
        for headers in ({}, {"HX-Request": "true"}):
            response = client.post("/questions/edges", data=data, headers=headers)
            assert response.status_code == 400, data
    edges = all_edges(db)
    assert [e.id for e in edges] == [existing.id] and edges[0].status == "suggested"


def test_manual_edge_that_was_rejected_is_400(client, db):
    a, b, edge = suggested(db, "excludes")
    reject_edge(db, edge)
    db.commit()
    response = client.post(
        "/questions/edges", data={"from_id": a.id, "to_id": b.id, "kind": "excludes"}
    )
    assert response.status_code == 400
    assert "уже есть" in response.text
    assert all_edges(db)[0].status == "rejected"


def test_manual_edge_needs_numbers(client):
    response = client.post(
        "/questions/edges", data={"from_id": "x", "to_id": "1", "kind": "implies"}
    )
    assert response.status_code == 422


# --- graph page ---


def graph_data(text):
    """The `nodes` and `edges` the page hands to ECharts (the only place the data is in)."""
    nodes = re.search(r"var nodes = (.*);\n", text)
    edges = re.search(r"var edges = (.*);\n", text)
    assert nodes and edges
    return json.loads(nodes.group(1)), json.loads(edges.group(1))


def test_unknown_question_graph_is_404(client):
    assert client.get("/questions/999999/graph").status_code == 404


def test_graph_of_isolated_question_has_one_node_and_no_edges(client, db):
    q = make_question(db, "Одинокий вопрос", None, [0.5, 0.6])
    response = client.get(f"/questions/{q.id}/graph")
    assert response.status_code == 200
    assert "Связей нет" in response.text
    assert 'style="' not in response.text
    nodes, edges = graph_data(response.text)
    assert [(n["name"], n["channels"], n["depth"]) for n in nodes] == [(str(q.id), 2, 0)]
    assert edges == []


def test_graph_is_the_neighbourhood_in_both_directions_without_rejected(client, db):
    a, b, c, d, e, f = (create_question(db, f"Вопрос {n}") for n in "ABCDEF")
    confirmed = add_edge(db, a.id, b.id, "implies")
    confirm_edge(db, confirmed)
    add_edge(db, c.id, b.id, "excludes")  # suggested, points at the centre
    add_edge(db, c.id, d.id, "refines")  # second step
    add_edge(db, d.id, e.id, "refines")  # third step: out
    rejected = add_edge(db, f.id, b.id, "implies")
    reject_edge(db, rejected)
    position(db, make_channel(db, 1), 1, b, 0.5)
    db.commit()
    text = client.get(f"/questions/{b.id}/graph").text
    nodes, edges = graph_data(text)
    assert {n["name"]: n["depth"] for n in nodes} == {
        str(b.id): 0,
        str(a.id): 1,
        str(c.id): 1,
        str(d.id): 2,
    }
    assert {n["name"]: n["channels"] for n in nodes}[str(b.id)] == 1
    assert {(x["source"], x["target"], x["kind"], x["status"]) for x in edges} == {
        (str(a.id), str(b.id), "implies", "confirmed"),
        (str(c.id), str(b.id), "excludes", "suggested"),
        (str(c.id), str(d.id), "refines", "suggested"),
    }
    assert "Вопрос E" not in text and "Вопрос F" not in text
    # the table without JS: both ends of every edge link to their pages
    assert f'href="/questions/{a.id}"' in text and f'href="/questions/{d.id}"' in text
    assert "предложено" in text and "подтверждено" in text
    assert "dashed" in text and "echarts.format.encodeHTML" in text


def test_graph_shows_author_edges(client, db):
    cond, q, forecast = condition_pair(db)
    text = client.get(f"/questions/{q.id}/graph").text
    _, edges = graph_data(text)
    assert [(x["kind"], x["status"]) for x in edges] == [("condition", "confirmed")]
    assert "условие для" in text


def test_graph_escapes_question_text(client, db):
    xss = "<img src=x onerror=alert(1)>"
    a = create_question(db, xss)
    b = create_question(db, "Второй")
    add_edge(db, a.id, b.id, "implies")
    db.commit()
    text = client.get(f"/questions/{b.id}/graph").text
    assert xss not in text
    nodes, _ = graph_data(text)
    assert xss in {n["text"] for n in nodes}
    assert 'style="' not in text


def test_graph_of_merged_question_links_to_target(client, db):
    source = create_question(db, "Слитый")
    target = create_question(db, "Целевой")
    source.merged_into_id = target.id
    db.commit()
    response = client.get(f"/questions/{source.id}/graph")
    assert response.status_code == 200
    assert f'href="/questions/{target.id}/graph"' in response.text
    assert "echarts" not in response.text


def test_question_page_links_to_graph(client, db):
    q = make_question(db, "Вопрос", None, [0.5])
    assert f'href="/questions/{q.id}/graph"' in client.get(f"/questions/{q.id}").text
    merged = create_question(db, "Слитый")
    merged.merged_into_id = q.id
    db.commit()
    assert "/graph" not in client.get(f"/questions/{merged.id}").text


HX = {"HX-Request": "true"}


def hinted(db, hint, outcome=None, polarities=("same", "opposite")):
    """A question with one forecast per polarity and the given hint."""
    q = create_question(db, "Вопрос с подсказкой", deadline=date(2030, 1, 15))
    base = db.info.setdefault("hint_channel_n", 100)
    db.info["hint_channel_n"] = base + len(polarities)
    forecasts = [
        position(db, make_channel(db, base + i), 1, q, 0.6, polarity=p)
        for i, p in enumerate(polarities)
    ]
    q.hint = hint
    q.hint_at = datetime(2030, 1, 20, tzinfo=UTC)
    q.outcome = outcome
    db.commit()
    return q, forecasts


def yes_hint(post_ids=(), reason="ЦБ объявил о снижении"):
    return {"outcome": "yes", "post_ids": list(post_ids), "reason": reason, "model": "m"}


def test_hint_block_shows_outcome_reason_and_post_links(client, db):
    q, (forecast, _) = hinted(db, yes_hint([0]))
    post = db.get(Post, forecast.post_id)
    q.hint = yes_hint([post.id, 999999], reason="<b>ЦБ</b> снизил")
    db.commit()
    text = client.get(f"/questions/{q.id}").text
    assert 'id="outcome-hint"' in text
    assert "&lt;b&gt;ЦБ&lt;/b&gt; снизил" in text  # model text is escaped
    assert f'href="{post.url}"' in text
    assert f"пост №{post.id}</a>" in text
    assert "пост №999999" in text and 'href="None"' not in text  # unknown post: no link
    assert f'action="/questions/{q.id}/hint/accept"' in text
    assert f'action="/questions/{q.id}/hint/reject"' in text


def test_post_without_url_is_listed_without_a_link(client, db):
    q, (forecast, _) = hinted(db, yes_hint())
    post = db.get(Post, forecast.post_id)
    post.url = None
    q.hint = yes_hint([post.id])
    db.commit()
    text = client.get(f"/questions/{q.id}").text
    assert f"пост №{post.id}" in text and f"пост №{post.id}</a>" not in text


def test_no_hint_means_no_block_and_no_badge(client, db):
    q, _ = hinted(db, None)
    assert 'id="outcome-hint"' not in client.get(f"/questions/{q.id}").text
    assert "есть подсказка" not in client.get("/questions").text


def test_unclear_and_error_hints_have_only_reject(client, db):
    for hint in (
        {"outcome": "unclear", "post_ids": [], "reason": "Нет постов по теме"},
        {"error": "Негодный ответ модели"},
    ):
        q, _ = hinted(db, hint)
        text = client.get(f"/questions/{q.id}").text
        assert 'id="outcome-hint"' in text
        assert f"/questions/{q.id}/hint/accept" not in text
        assert f'action="/questions/{q.id}/hint/reject"' in text
    assert "Негодный ответ модели" in text


def test_list_badge_only_for_a_hint_without_error_and_without_outcome(client, db):
    ready, _ = hinted(db, yes_hint())
    assert "есть подсказка" in client.get("/questions").text
    ready.hint = {"error": "x"}
    db.commit()
    assert "есть подсказка" not in client.get("/questions").text
    ready.hint = yes_hint()
    ready.outcome = "yes"
    db.commit()
    assert "есть подсказка" not in client.get("/questions").text


def test_accept_hint_sets_outcome_of_question_and_forecasts_and_keeps_the_hint(client, db):
    q, (same, opposite) = hinted(db, yes_hint())
    response = client.post(f"/questions/{q.id}/hint/accept")
    assert response.status_code == 303
    assert response.headers["location"] == f"/questions/{q.id}"
    db.expire_all()
    assert q.outcome == "yes" and q.resolved_at is not None
    assert (same.outcome, opposite.outcome) == ("yes", "no")  # polarity is taken into account
    assert q.hint["outcome"] == "yes"  # the record stays
    text = client.get(f"/questions/{q.id}").text
    assert f"/questions/{q.id}/hint/accept" not in text  # outcome is set: no accept button


def test_accept_hint_htmx_redirects(client, db):
    q, _ = hinted(db, {"outcome": "no", "post_ids": [], "reason": "r"})
    response = client.post(f"/questions/{q.id}/hint/accept", headers=HX)
    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == f"/questions/{q.id}"
    db.expire_all()
    assert q.outcome == "no"


@pytest.mark.parametrize(
    "hint",
    [
        {"outcome": "unclear", "post_ids": [], "reason": "r"},
        {"error": "x"},
        {"outcome": "yes", "error": "x"},
        {"outcome": "void"},
        None,
    ],
)
def test_accept_unusable_hint_is_400_and_nothing_changes(client, db, hint):
    q, (forecast, _) = hinted(db, hint)
    response = client.post(f"/questions/{q.id}/hint/accept")
    assert response.status_code == 400
    response = client.post(f"/questions/{q.id}/hint/accept", headers=HX)
    assert response.status_code == 400 and "status fail" in response.text
    db.expire_all()
    assert q.outcome is None and forecast.outcome is None and q.resolved_at is None


def test_hint_does_not_overwrite_the_outcome_of_the_author(client, db):
    q, (forecast, _) = hinted(db, yes_hint(), outcome="no")
    response = client.post(f"/questions/{q.id}/hint/accept")
    assert response.status_code == 400
    db.expire_all()
    assert q.outcome == "no"


def test_accept_for_merged_or_unknown_question_is_rejected(client, db):
    q, _ = hinted(db, yes_hint())
    target = create_question(db, "Другой")
    q.merged_into_id = target.id
    db.commit()
    assert client.post(f"/questions/{q.id}/hint/accept").status_code == 400
    db.expire_all()
    assert q.outcome is None
    assert client.post("/questions/999999/hint/accept").status_code == 404
    assert client.post("/questions/999999/hint/reject").status_code == 404


def test_reject_hint_clears_it_and_keeps_hint_at(client, db):
    q, _ = hinted(db, yes_hint())
    before = q.hint_at
    response = client.post(f"/questions/{q.id}/hint/reject")
    assert response.status_code == 303
    db.expire_all()
    assert q.hint is None and q.hint_at == before and q.outcome is None
    text = client.get(f"/questions/{q.id}").text
    assert 'id="outcome-hint"' not in text
    assert "есть подсказка" not in client.get("/questions").text


def test_reject_works_for_error_hint_and_htmx(client, db):
    q, _ = hinted(db, {"error": "x"})
    response = client.post(f"/questions/{q.id}/hint/reject", headers=HX)
    assert response.headers["HX-Redirect"] == f"/questions/{q.id}"
    db.expire_all()
    assert q.hint is None and q.hint_at is not None


def test_reject_without_hint_is_400(client, db):
    q, _ = hinted(db, None)
    assert client.post(f"/questions/{q.id}/hint/reject").status_code == 400
