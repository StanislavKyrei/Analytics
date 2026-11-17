import json
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from core.db.models import Channel, Forecast
from core.forecasts import local_today
from core.questions.store import create_question
from tests.test_forecasts import add_forecast, make_channel, make_extraction
from web.app import app
from web.deps import get_session

HX = {"HX-Request": "true"}


@pytest.fixture
def client(db: Session, monkeypatch) -> Iterator[TestClient]:
    monkeypatch.setattr("web.templating.session_factory", lambda: nullcontext(db))
    app.dependency_overrides[get_session] = lambda: db
    yield TestClient(app, follow_redirects=False)
    app.dependency_overrides.clear()


def seed(db: Session) -> dict[str, int]:
    """One forecast of each status in channel `alpha`, plus one due forecast in `beta`."""
    today = local_today()
    alpha = make_channel(db, 1, "alpha")
    post, extraction = make_extraction(db, alpha, 1)
    ids = {
        "due": add_forecast(
            db,
            post,
            extraction,
            "a",
            text="Просроченный прогноз",
            criterion="Критерий просрочки",
            probability=0.75,
            deadline=today - timedelta(days=3),
        ).id,
        "open": add_forecast(
            db, post, extraction, "b", text="Будущий прогноз", deadline=today + timedelta(days=30)
        ).id,
        "unver": add_forecast(
            db, post, extraction, "c", text="Прогноз без срока", deadline_text="когда-нибудь"
        ).id,
        "resolved": add_forecast(
            db,
            post,
            extraction,
            "d",
            text="Проверенный прогноз",
            deadline=today - timedelta(days=9),
            outcome="yes",
        ).id,
    }
    beta = make_channel(db, 2, "beta")
    post_b, extraction_b = make_extraction(db, beta, 1)
    ids["beta_due"] = add_forecast(
        db, post_b, extraction_b, "a", text="Прогноз беты", deadline=today - timedelta(days=1)
    ).id
    db.commit()
    return ids


def outcome_of(db: Session, forecast_id: int) -> str | None:
    db.expire_all()
    return db.get(Forecast, forecast_id).outcome


# --- tabs ---


def test_default_tab_is_due(client, db):
    seed(db)
    html = client.get("/forecasts").text
    assert "Просроченный прогноз" in html
    assert "Прогноз беты" in html
    assert "Будущий прогноз" not in html
    assert "Прогноз без срока" not in html
    assert "Проверенный прогноз" not in html
    assert "К проверке (2)" in html


def test_due_row_fields(client, db):
    ids = seed(db)
    html = client.get("/forecasts").text
    assert "Критерий: Критерий просрочки" in html
    assert "75%" in html
    assert 'href="/channels/' in html and "@alpha" in html
    assert 'href="https://t.me/alpha/1"' in html
    assert 'rel="noopener noreferrer"' in html
    assert f'action="/forecasts/{ids["due"]}/outcome"' in html
    for label in (">Да<", ">Нет<", ">Аннулировать<"):
        assert label in html
    assert ">Сбросить<" not in html


def test_condition_shown_under_text_only_when_present(client, db):
    ids = seed(db)
    db.get(Forecast, ids["due"]).condition = "если <b>ОПЕК+</b> договорится"
    db.commit()
    html = client.get("/forecasts").text
    assert "Условие: если &lt;b&gt;ОПЕК+&lt;/b&gt; договорится" in html
    assert html.count("Условие:") == 1  # rows with NULL show nothing


def test_condition_shown_in_outcome_response(client, db):
    ids = seed(db)
    db.get(Forecast, ids["due"]).condition = "если рынок вырастет"
    db.commit()
    html = client.post(
        f"/forecasts/{ids['due']}/outcome", data={"outcome": "yes", "tab": "all"}, headers=HX
    ).text
    assert "Условие: если рынок вырастет" in html


def test_all_tab_shows_everything_with_outcome_and_reset(client, db):
    seed(db)
    html = client.get("/forecasts?tab=all").text
    for text in (
        "Просроченный прогноз",
        "Будущий прогноз",
        "Прогноз без срока",
        "Проверенный прогноз",
    ):
        assert text in html
    assert "проверен: сбылся" in html
    assert "ждёт срока" in html
    assert "когда-нибудь" in html
    assert html.count(">Сбросить<") == 1


def test_unverifiable_tab(client, db):
    seed(db)
    html = client.get("/forecasts?tab=unverifiable").text
    assert "Прогноз без срока" in html
    assert "Просроченный прогноз" not in html
    assert "Найдено: 1" in html


def test_unknown_tab_is_400(client, db):
    assert client.get("/forecasts?tab=zzz").status_code == 400


def test_empty_list_message(client, db):
    html = client.get("/forecasts?tab=all").text
    assert "Прогнозов нет." in html


def test_forecasts_menu_item_is_not_a_stub(client, db):
    html = client.get("/forecasts").text
    assert "Прогнозы" in html
    assert "заглуш" not in html.lower()


# --- filters ---


def test_all_tab_status_filter(client, db):
    seed(db)
    html = client.get("/forecasts?tab=all&status=resolved").text
    assert "Проверенный прогноз" in html
    assert "Просроченный прогноз" not in html
    html = client.get("/forecasts?tab=all&status=open").text
    assert "Будущий прогноз" in html
    assert "Проверенный прогноз" not in html
    html = client.get("/forecasts?tab=all&status=").text
    assert "Проверенный прогноз" in html and "Будущий прогноз" in html


def test_unknown_status_is_400(client, db):
    seed(db)
    response = client.get("/forecasts?tab=all&status=bogus")
    assert response.status_code == 400
    assert "Статус прогноза" in response.text


def test_channel_filter(client, db):
    seed(db)

    beta = db.query(Channel).filter_by(username="beta").one()
    html = client.get(f"/forecasts?tab=all&channel_id={beta.id}").text
    assert "Прогноз беты" in html
    assert "Просроченный прогноз" not in html
    html = client.get("/forecasts?tab=due&channel_id=").text
    assert "Прогноз беты" in html and "Просроченный прогноз" in html
    assert client.get("/forecasts?channel_id=abc").status_code == 400


def test_status_filter_ignored_on_fixed_tab(client, db):
    seed(db)
    html = client.get("/forecasts?tab=due&status=resolved").text
    assert "Просроченный прогноз" in html
    assert "Проверенный прогноз" not in html


def test_pagination_by_50(client, db):
    channel = make_channel(db, 1, "bulk")
    post, extraction = make_extraction(db, channel, 1)
    past = local_today() - timedelta(days=5)
    for i in range(55):
        add_forecast(db, post, extraction, f"c{i}", text=f"Массовый {i:02d}", deadline=past)
    db.commit()
    first = client.get("/forecasts?tab=due").text
    assert first.count('id="forecast-') == 50
    assert "дальше →" in first and "← назад" not in first
    assert 'href="/forecasts?tab=due&amp;page=2"' in first
    second = client.get("/forecasts?tab=due&page=2").text
    assert second.count('id="forecast-') == 5
    assert "← назад" in second and "дальше →" not in second
    assert "Найдено: 55" in second


def test_pager_keeps_filters(client, db):
    channel = make_channel(db, 1, "bulk")
    post, extraction = make_extraction(db, channel, 1)
    for i in range(51):
        add_forecast(db, post, extraction, f"c{i}", text="Т")
    db.commit()
    html = client.get(f"/forecasts?tab=all&channel_id={channel.id}&status=unverifiable").text
    assert (
        f"/forecasts?tab=all&amp;channel_id={channel.id}&amp;status=unverifiable&amp;page=2" in html
    )


# --- outcome buttons ---


@pytest.mark.parametrize("outcome", ["yes", "no", "void"])
def test_outcome_in_due_tab_removes_row(client, db, outcome):
    ids = seed(db)
    response = client.post(
        f"/forecasts/{ids['due']}/outcome", data={"outcome": outcome, "tab": "due"}, headers=HX
    )
    assert response.status_code == 200
    assert response.text == ""
    assert outcome_of(db, ids["due"]) == outcome
    db.expire_all()
    assert db.get(Forecast, ids["due"]).resolved_at is not None
    assert "Просроченный прогноз" not in client.get("/forecasts").text


def test_outcome_in_all_tab_returns_updated_row(client, db):
    ids = seed(db)
    response = client.post(
        f"/forecasts/{ids['open']}/outcome", data={"outcome": "no", "tab": "all"}, headers=HX
    )
    assert response.status_code == 200
    assert f'id="forecast-{ids["open"]}"' in response.text
    assert "проверен: не сбылся" in response.text
    assert ">Сбросить<" in response.text
    assert outcome_of(db, ids["open"]) == "no"


def test_reset_outcome(client, db):
    ids = seed(db)
    response = client.post(
        f"/forecasts/{ids['resolved']}/outcome", data={"outcome": "none", "tab": "all"}, headers=HX
    )
    assert response.status_code == 200
    assert ">Да<" in response.text and ">Сбросить<" not in response.text
    assert outcome_of(db, ids["resolved"]) is None
    db.expire_all()
    assert db.get(Forecast, ids["resolved"]).resolved_at is None


def test_outcome_unknown_forecast_is_404(client, db):
    response = client.post("/forecasts/999999/outcome", data={"outcome": "yes"}, headers=HX)
    assert response.status_code == 404


def test_outcome_invalid_is_400_and_changes_nothing(client, db):
    ids = seed(db)
    for bad in ("maybe", ""):
        response = client.post(
            f"/forecasts/{ids['due']}/outcome", data={"outcome": bad, "tab": "due"}, headers=HX
        )
        assert response.status_code == 400
        assert "Исход прогноза" in response.text
    assert outcome_of(db, ids["due"]) is None


def test_outcome_without_htmx_redirects(client, db):
    ids = seed(db)
    response = client.post(
        f"/forecasts/{ids['due']}/outcome", data={"outcome": "yes", "tab": "all"}
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/forecasts?tab=all"
    assert outcome_of(db, ids["due"]) == "yes"


# --- forecasts from a previous extraction ---


def seed_previous(db: Session) -> dict[str, int]:
    """A current forecast, a resolved one in a non-current extraction, and a hidden one."""
    channel = make_channel(db, 1, "alpha")
    post, old = make_extraction(db, channel, 1, is_current=False)
    ids = {
        "old_resolved": add_forecast(
            db, post, old, "a", text="Старый проверенный", outcome="yes"
        ).id,
        "old_hidden": add_forecast(db, post, old, "b", text="Старый без исхода").id,
    }
    new_post, new = make_extraction(db, channel, 2)
    ids["current"] = add_forecast(db, new_post, new, "a", text="Текущий прогноз").id
    db.commit()
    return ids


def test_from_previous_mark_only_for_non_current_extraction(client, db):
    seed_previous(db)
    html = client.get("/forecasts?tab=all").text
    assert "Старый проверенный" in html
    assert "Текущий прогноз" in html
    assert "Старый без исхода" not in html
    assert html.count("из прошлого извлечения") == 1
    old_row = html[html.index("Старый проверенный") :]
    assert old_row.index("из прошлого извлечения") < old_row.index("</tr>")
    assert "из прошлого извлечения" in client.get("/forecasts?tab=all&status=resolved").text


def test_no_mark_for_current_forecasts(client, db):
    seed(db)
    assert "из прошлого извлечения" not in client.get("/forecasts?tab=all").text


def test_outcome_of_previous_forecast_works_and_keeps_mark(client, db):
    ids = seed_previous(db)
    response = client.post(
        f"/forecasts/{ids['old_resolved']}/outcome",
        data={"outcome": "no", "tab": "all"},
        headers=HX,
    )
    assert response.status_code == 200
    assert outcome_of(db, ids["old_resolved"]) == "no"
    assert "из прошлого извлечения" in response.text
    # the reset works the same way; the row keeps the mark
    response = client.post(
        f"/forecasts/{ids['old_resolved']}/outcome",
        data={"outcome": "none", "tab": "all"},
        headers=HX,
    )
    assert response.status_code == 200
    assert outcome_of(db, ids["old_resolved"]) is None
    assert "из прошлого извлечения" in response.text
    # a current forecast row has no mark
    response = client.post(
        f"/forecasts/{ids['current']}/outcome", data={"outcome": "yes", "tab": "all"}, headers=HX
    )
    assert outcome_of(db, ids["current"]) == "yes"
    assert "из прошлого извлечения" not in response.text


# --- rating ---


def rated(db: Session, tg_id: int, username: str, outcomes: list[tuple[str, float | None]]):
    """Channel with one forecast per (outcome, probability) pair; returns the channel."""
    channel = make_channel(db, tg_id, username)
    for i, (outcome, probability) in enumerate(outcomes):
        post, extraction = make_extraction(db, channel, i + 1)
        add_forecast(db, post, extraction, "c1", outcome=outcome, probability=probability)
    db.commit()
    return channel


def test_rating_tab_is_listed_and_empty(client, db):
    html = client.get("/forecasts?tab=rating").text
    assert "Рейтинг" in html
    assert "Исходов пока нет." in html
    assert "Точность высказанных прогнозов, а не предсказательная сила" in html
    assert "Найдено" not in html
    assert 'name="channel_id"' not in html
    assert 'href="/forecasts?tab=rating"' not in html  # the current tab is not a link
    assert 'href="/forecasts?tab=rating"' in client.get("/forecasts").text


def test_rating_table_shown_and_few_data(client, db):
    # alpha: 10 forecasts at p = 0.8, 8 of them came true
    outcomes = [("yes", 0.8)] * 8 + [("no", 0.8)] * 2
    alpha = rated(db, 1, "alpha", outcomes)
    beta = rated(db, 2, "beta", [("yes", 0.9), ("no", 0.9)])
    html = client.get("/forecasts?tab=rating").text
    assert f'href="/channels/{alpha.id}"' in html and "@alpha" in html
    assert f'href="/channels/{beta.id}"' in html and "@beta" in html
    # alpha Brier = (8 * 0.04 + 2 * 0.64) / 10 = 0.16; its hit share is 80%
    assert "0.160" in html
    assert "80%" in html
    # beta has n = 2 < 10: only n and "мало данных"
    assert "мало данных (n &lt; 10)" in html
    assert html.index("@alpha") < html.index("@beta")
    assert "Исходов пока нет." not in html


def test_rating_tab_ignores_filters_and_keeps_other_tabs(client, db):
    seed(db)
    assert client.get("/forecasts?tab=rating&status=bogus").status_code == 400
    assert client.get("/forecasts?tab=rating&channel_id=abc").status_code == 400
    html = client.get("/forecasts?tab=due").text
    assert "Просроченный прогноз" in html and "Доля верных" not in html


# --- rating block on the channel page ---


def test_channel_page_rating_block_empty(client, db):
    channel = make_channel(db, 1, "alpha")
    db.commit()
    html = client.get(f"/channels/{channel.id}").text
    assert "Рейтинг точности" in html
    assert "Исходов пока нет." in html
    assert "Точность высказанных прогнозов, а не предсказательная сила" in html


def test_channel_page_rating_block_few_data(client, db):
    channel = rated(db, 1, "alpha", [("yes", 0.8)] * 3)
    html = client.get(f"/channels/{channel.id}").text
    assert "Мало данных (n = 3 из 10)" in html
    assert "Доля верных" not in html


def test_channel_page_rating_block_values(client, db):
    channel = rated(db, 1, "alpha", [("yes", 0.8)] * 8 + [("no", 0.8)] * 2)
    html = client.get(f"/channels/{channel.id}").text
    assert "Мало данных" not in html
    assert "<dt>Brier</dt><dd>0.160</dd>" in html
    assert "<dt>Сглаженный</dt><dd>0.160</dd>" in html  # the only channel: mean equals itself
    assert "<dt>Доля верных</dt><dd>80%</dd>" in html
    assert "<dt>n</dt><dd>10</dd>" in html


def test_channel_page_rating_block_other_channel_not_mixed(client, db):
    rated(db, 1, "alpha", [("yes", 0.8)] * 10)
    beta = make_channel(db, 2, "beta")
    db.commit()
    html = client.get(f"/channels/{beta.id}").text
    assert "Исходов пока нет." in html
    assert "<dt>Brier</dt>" not in html


@pytest.mark.parametrize("page", ["0", "-1", "10001", str(10**20)])
def test_page_out_of_range_is_422(client, page):
    assert client.get("/forecasts", params={"page": page}).status_code == 422


# --- forecasts with a question ---


def seed_question_forecast(db: Session, outcome: str | None = None) -> tuple[int, int]:
    channel = make_channel(db, 1, "alpha")
    post, extraction = make_extraction(db, channel, 1)
    question = create_question(db, "Нефть выше 100?")
    forecast = add_forecast(
        db,
        post,
        extraction,
        "q",
        text="Нефть вырастет",
        question_id=question.id,
        polarity="same",
        outcome=outcome,
        deadline=local_today() - timedelta(days=1),
    )
    db.commit()
    return forecast.id, question.id


@pytest.mark.parametrize("outcome", [None, "yes"])
def test_question_forecast_row_has_link_and_no_outcome_buttons(client, db, outcome):
    forecast_id, question_id = seed_question_forecast(db, outcome)
    html = client.get("/forecasts?tab=all").text
    assert f'<a href="/questions/{question_id}">Вопрос №{question_id}</a>' in html
    assert f'action="/forecasts/{forecast_id}/outcome"' not in html
    for label in (">Да<", ">Нет<", ">Аннулировать<", ">Сбросить<"):
        assert label not in html


def test_forecast_without_question_has_no_question_link(client, db):
    seed(db)
    html = client.get("/forecasts").text
    assert "Вопрос №" not in html
    assert ">Да<" in html


@pytest.mark.parametrize("htmx", [True, False])
def test_outcome_of_forecast_with_question_is_400_and_changes_nothing(client, db, htmx):
    forecast_id, _ = seed_question_forecast(db)
    response = client.post(
        f"/forecasts/{forecast_id}/outcome",
        data={"outcome": "yes", "tab": "due"},
        headers=HX if htmx else {},
    )
    assert response.status_code == 400
    assert "Исход ставится вопросу" in response.text
    assert outcome_of(db, forecast_id) is None


def test_reset_outcome_of_forecast_with_question_is_400(client, db):
    forecast_id, _ = seed_question_forecast(db, "yes")
    response = client.post(
        f"/forecasts/{forecast_id}/outcome", data={"outcome": "none", "tab": "all"}, headers=HX
    )
    assert response.status_code == 400
    assert outcome_of(db, forecast_id) == "yes"


# --- calibration and skill ---


def closed(db: Session, tg_id: int, username: str, items: list[tuple[int, float, str]]):
    """Channel with one closed forecast per (level, probability, outcome); returns the channel."""
    channel = make_channel(db, tg_id, username)
    for i, (level, probability, outcome) in enumerate(items):
        post, extraction = make_extraction(db, channel, i + 1)
        add_forecast(
            db,
            post,
            extraction,
            "c1",
            confidence_level=level,
            probability=probability,
            outcome=outcome,
        )
    db.commit()
    return channel


def test_calibration_tab_is_listed_and_empty(client, db):
    html = client.get("/forecasts?tab=calibration").text
    assert 'href="/forecasts?tab=calibration"' in client.get("/forecasts").text
    assert 'href="/forecasts?tab=calibration"' not in html
    assert "Нет уровня, где закрыто хотя бы 5 прогнозов." in html
    assert 'id="calibration-chart"' not in html
    assert 'name="channel_id"' in html


def test_calibration_tab_table_and_chart_data(client, db):
    closed(db, 1, "alpha", [(3, 0.6, "yes")] * 3 + [(3, 0.6, "no")] * 2)
    html = client.get("/forecasts?tab=calibration").text
    assert "уровень 3" in html
    assert "<td>уровень 3</td>" in html
    assert '<td class="num">60%</td>' in html
    assert 'id="calibration-chart"' in html
    assert "/static/echarts.min.js" in html
    assert json.dumps("уровень 3 (n=5)") in html  # chart label (tojson escapes non-ASCII)
    assert "Нет уровня" not in html


def test_calibration_tab_channel_filter(client, db):
    alpha = closed(db, 1, "alpha", [(3, 0.6, "yes")] * 5)
    closed(db, 2, "beta", [(3, 0.6, "no")] * 5 + [(8, 0.9, "yes")] * 5)
    html = client.get(f"/forecasts?tab=calibration&channel_id={alpha.id}").text
    assert json.dumps("уровень 3 (n=5)") in html
    assert json.dumps("уровень 8 (n=5)") not in html
    assert f'<option value="{alpha.id}" selected>' in html
    both = client.get("/forecasts?tab=calibration").text
    assert json.dumps("уровень 3 (n=10)") in both and json.dumps("уровень 8 (n=5)") in both
    assert client.get("/forecasts?tab=calibration&channel_id=abc").status_code == 400


def test_rating_table_shows_skill(client, db):
    rated(db, 1, "alpha", [("yes", 0.9)] * 5 + [("no", 0.1)] * 5)
    rated(db, 2, "beta", [("yes", 0.1)] * 5 + [("no", 0.9)] * 5)
    rated(db, 3, "gamma", [("yes", 0.8)])
    html = client.get("/forecasts?tab=rating").text
    assert "Навык" in html
    assert "+0.96" in html  # 1 - 0.01 / 0.25 for alpha
    assert "-2.25" in html  # 1 - 0.81 / B_ref for beta (r = 11 / 21)
