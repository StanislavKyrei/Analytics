from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from core.db.models import LlmUsage
from core.db.settings import get_setting, set_setting
from web.app import app
from web.deps import get_session
from web.routes.settings import CALLS_LIMIT, budget_overview, build_context, purpose_label


@pytest.fixture
def client(db: Session, monkeypatch) -> Iterator[TestClient]:
    monkeypatch.setattr("web.templating.session_factory", lambda: nullcontext(db))
    app.dependency_overrides[get_session] = lambda: db
    yield TestClient(app, follow_redirects=False)
    app.dependency_overrides.clear()


def add_usage(db: Session, purpose="extraction", cost=0.1, **kw) -> LlmUsage:
    values = dict(
        ts=datetime.now(UTC),
        purpose=purpose,
        priority="daily",
        model="deepseek-flash",
        input_tokens=800,
        cached_tokens=200,
        output_tokens=100,
        cost_usd=cost,
        items=10,
    )
    row = LlmUsage(**(values | kw))
    db.add(row)
    db.commit()
    return row


def configure(db: Session, limit=20, reserve=8) -> None:
    set_setting(db, "monthly_limit_usd", limit)
    set_setting(db, "reserve_usd", reserve)
    db.commit()


def test_budget_overview(db: Session):
    configure(db)
    add_usage(db, cost=0.10)
    add_usage(db, cost=0.25, purpose="digest")
    b = budget_overview(db)
    assert b["spent"] == pytest.approx(0.35)
    assert b["left_limit"] == pytest.approx(19.65)
    assert b["left_reserve"] == pytest.approx(11.65)


def test_budget_overview_never_negative(db: Session):
    configure(db, limit=5, reserve=3)
    add_usage(db, cost=4.0)
    b = budget_overview(db)
    assert b["left_limit"] == pytest.approx(1.0)
    assert b["left_reserve"] == 0.0  # 5 - 3 - 4 < 0
    add_usage(db, cost=2.0)
    assert budget_overview(db)["left_limit"] == 0.0


def test_purpose_label():
    assert purpose_label("digest") == "сводка"
    assert purpose_label("unknown") == "unknown"


def test_build_context_calls_limited_and_ordered(db: Session):
    now = datetime.now(UTC)
    for i in range(CALLS_LIMIT + 5):
        add_usage(db, ts=now - timedelta(minutes=i), cost=0.001)
    calls = build_context(db)["calls"]
    assert len(calls) == CALLS_LIMIT
    assert calls[0].ts > calls[-1].ts


def test_page_with_usage(client: TestClient, db: Session):
    configure(db)
    add_usage(db, cost=0.10)
    add_usage(db, cost=0.20)
    add_usage(db, cost=0.05, purpose="digest", items=None, cached_tokens=0, input_tokens=0)
    add_usage(db, cost=0.0, purpose="ping", ok=False, error="boom failure", items=None)

    response = client.get("/settings")
    assert response.status_code == 200
    html = response.text
    assert "$0.3500" in html  # spent this month
    assert "$19.65" in html  # left until the limit
    assert "$11.65" in html  # left until the reserve
    assert "$0.0150" in html  # average extraction price: 0.30 / 20 posts
    assert "20.0%" in html  # cache share: 400 / 2000
    assert "извлечение" in html and "сводка" in html
    assert "boom failure" in html  # failed call is shown
    assert "/static/echarts.min.js" in html and "spend-chart" in html
    assert "http://" not in html and "https://" not in html  # no external CDN


def test_page_without_data(client: TestClient, db: Session):
    configure(db)
    response = client.get("/settings")
    assert response.status_code == 200
    assert "Вызовов LLM пока не было" in response.text
    assert "spend-chart" not in response.text
    assert "$20.00" in response.text  # nothing spent: left until the limit is the limit


def test_page_is_not_a_stub(client: TestClient, db: Session):
    configure(db)
    assert "Остаток до лимита" in client.get("/settings").text


def test_ignores_other_months(client: TestClient, db: Session):
    configure(db)
    add_usage(db, cost=3.0, ts=datetime.now(UTC) - timedelta(days=62))
    context = build_context(db)
    assert context["budget"]["spent"] == 0.0
    assert context["by_purpose"] == {}
    assert context["chart"]["days"] == []


# --- Editing forms ---

HX = {"HX-Request": "true"}


def snapshot(db: Session) -> dict:
    keys = (
        "monthly_limit_usd",
        "reserve_usd",
        "llm_prices",
        "peak_hours_utc",
        "digest_times",
        "confidence_scale",
        "roles",
        "schools",
    )
    return {k: get_setting(db, k) for k in keys}


def test_page_has_all_forms(client: TestClient, db: Session):
    html = client.get("/settings").text
    for action in ("limits", "prices", "peak", "digest-times", "confidence", "roles", "schools"):
        assert f'hx-post="/settings/{action}"' in html
    assert 'value="1-4, 6-10"' in html
    assert 'value="08:30, 19:00"' in html
    assert 'name="p6" value="0.95"' in html
    assert "/static/htmx.min.js" in html


def test_save_limits(client: TestClient, db: Session):
    response = client.post("/settings/limits", data={"limit": "30,5", "reserve": "10"})
    assert response.status_code == 200
    assert "Сохранено" in response.text
    assert get_setting(db, "monthly_limit_usd") == 30.5
    assert get_setting(db, "reserve_usd") == 10


def test_save_limits_htmx_returns_section_only(client: TestClient, db: Session):
    response = client.post("/settings/limits", data={"limit": "25", "reserve": "5"}, headers=HX)
    assert response.status_code == 200
    assert response.text.lstrip().startswith('<section id="sec-limits">')
    assert "<html" not in response.text and "Сохранено" in response.text
    assert get_setting(db, "monthly_limit_usd") == 25


@pytest.mark.parametrize(
    ("limit", "reserve", "text"),
    [
        ("10", "12", "Резерв не может быть больше лимита"),
        ("0", "0", "больше нуля"),
        ("-5", "0", "больше нуля"),
        ("10", "-1", "отрицательным"),
        ("abc", "1", "ожидается число"),
        ("nan", "1", "ожидается число"),
        ("10", "", "ожидается число"),
    ],
)
def test_limits_rejected(client: TestClient, db: Session, limit, reserve, text):
    before = snapshot(db)
    response = client.post("/settings/limits", data={"limit": limit, "reserve": reserve})
    assert response.status_code == 400
    assert text in response.text
    assert snapshot(db) == before


def test_limits_rejected_htmx_keeps_input(client: TestClient, db: Session):
    response = client.post("/settings/limits", data={"limit": "10", "reserve": "12"}, headers=HX)
    assert response.status_code == 400
    assert response.text.lstrip().startswith('<section id="sec-limits">')
    assert 'value="12"' in response.text  # the rejected input is shown again


def test_save_prices(client: TestClient, db: Session):
    data = {"input": "0.2", "input_cached": "0.005", "output": "0,8", "peak_multiplier": "3"}
    assert client.post("/settings/prices", data=data).status_code == 200
    assert get_setting(db, "llm_prices") == {
        "input": 0.2,
        "input_cached": 0.005,
        "output": 0.8,
        "peak_multiplier": 3,
    }


@pytest.mark.parametrize(
    ("field", "value", "text"),
    [
        ("input", "-1", "отрицательной"),
        ("output", "-0.1", "отрицательной"),
        ("input_cached", "x", "ожидается число"),
        ("peak_multiplier", "0.5", "не может быть меньше 1"),
    ],
)
def test_prices_rejected(client: TestClient, db: Session, field, value, text):
    data = {"input": "0.15", "input_cached": "0.003", "output": "0.6", "peak_multiplier": "2"}
    data[field] = value
    before = snapshot(db)
    response = client.post("/settings/prices", data=data)
    assert response.status_code == 400
    assert text in response.text
    assert snapshot(db) == before


def test_save_peak_hours(client: TestClient, db: Session):
    response = client.post("/settings/peak", data={"hours": "6-10; 0-2, 12 – 24"})
    assert response.status_code == 200
    assert get_setting(db, "peak_hours_utc") == [[0, 2], [6, 10], [12, 24]]
    assert 'value="0-2, 6-10, 12-24"' in response.text


def test_peak_hours_may_be_empty(client: TestClient, db: Session):
    assert client.post("/settings/peak", data={"hours": " "}).status_code == 200
    assert get_setting(db, "peak_hours_utc") == []


@pytest.mark.parametrize(
    ("hours", "text"),
    [
        ("1-25", "от 0 до 24"),
        ("30-31", "от 0 до 24"),
        ("5-5", "меньше часа конца"),
        ("10-4", "меньше часа конца"),
        ("abc", "ожидается интервал"),
        ("1-4, 3-6", "пересекаются"),
        ("1", "ожидается интервал"),
    ],
)
def test_peak_hours_rejected(client: TestClient, db: Session, hours, text):
    before = snapshot(db)
    response = client.post("/settings/peak", data={"hours": hours})
    assert response.status_code == 400
    assert text in response.text
    assert snapshot(db) == before


def test_adjacent_peak_intervals_allowed(client: TestClient, db: Session):
    assert client.post("/settings/peak", data={"hours": "1-4, 4-6"}).status_code == 200
    assert get_setting(db, "peak_hours_utc") == [[1, 4], [4, 6]]


def test_save_digest_times(client: TestClient, db: Session):
    response = client.post("/settings/digest-times", data={"times": "19:00, 8:30, 08:30"})
    assert response.status_code == 200
    assert get_setting(db, "digest_times") == ["08:30", "19:00"]


@pytest.mark.parametrize("times", ["", "24:00", "12:60", "8", "ab:cd", "08:30, 7pm", "12:5"])
def test_digest_times_rejected(client: TestClient, db: Session, times):
    before = snapshot(db)
    response = client.post("/settings/digest-times", data={"times": times})
    assert response.status_code == 400
    assert "ЧЧ:ММ" in response.text or "хотя бы одно" in response.text
    assert snapshot(db) == before


def confidence_data(**override) -> dict:
    data = {"p6": "0.95", "p5": "0.85", "p4": "0.7", "p3": "0.5", "p2": "0.3", "p1": "0.15"}
    data["p0"] = "0.05"
    return data | override


def test_save_confidence_keeps_hedges(client: TestClient, db: Session):
    before = get_setting(db, "confidence_scale")
    response = client.post("/settings/confidence", data=confidence_data(p6="1", p0="0"))
    assert response.status_code == 200
    after = get_setting(db, "confidence_scale")
    assert len(after) == 7
    assert [r["hedges"] for r in after] == [r["hedges"] for r in before]
    assert [r["level"] for r in after] == [r["level"] for r in before]
    probabilities = {r["level"]: r["probability"] for r in after}
    assert probabilities[6] == 1 and probabilities[0] == 0 and probabilities[3] == 0.5


@pytest.mark.parametrize(
    ("override", "text"),
    [
        ({"p6": "1.5"}, "от 0 до 1"),
        ({"p0": "-0.1"}, "от 0 до 1"),
        ({"p3": "abc"}, "ожидается число"),
        ({"p2": ""}, "ожидается число"),
        ({"p4": "0.4"}, "не может быть меньше"),  # level 4 below level 3 (0.5)
    ],
)
def test_confidence_rejected(client: TestClient, db: Session, override, text):
    before = snapshot(db)
    response = client.post("/settings/confidence", data=confidence_data(**override))
    assert response.status_code == 400
    assert text in response.text
    assert snapshot(db) == before


def test_save_roles_and_schools(client: TestClient, db: Session):
    response = client.post("/settings/roles", data={"text": " Аналитик \n\nРепортёр\nАналитик\r\n"})
    assert response.status_code == 200
    assert get_setting(db, "roles") == ["Аналитик", "Репортёр"]

    assert client.post("/settings/schools", data={"text": "реалисты\nлибералы"}).status_code == 200
    assert get_setting(db, "schools") == ["реалисты", "либералы"]
    assert client.post("/settings/schools", data={"text": ""}).status_code == 200
    assert get_setting(db, "schools") == []


def test_saved_roles_feed_channel_form(client: TestClient, db: Session):
    client.post("/settings/roles", data={"text": "Мой аналитик"})
    assert "Мой аналитик" in client.get("/channels").text


def test_too_long_role_rejected(client: TestClient, db: Session):
    before = snapshot(db)
    response = client.post("/settings/roles", data={"text": "я" * 101})
    assert response.status_code == 400
    assert snapshot(db) == before


def test_error_in_one_form_leaves_others_untouched(client: TestClient, db: Session):
    client.post("/settings/limits", data={"limit": "30", "reserve": "5"})
    client.post("/settings/peak", data={"hours": "bad"})
    assert get_setting(db, "monthly_limit_usd") == 30
    assert get_setting(db, "peak_hours_utc") == [[1, 4], [6, 10]]


def test_full_page_after_error_shows_message(client: TestClient, db: Session):
    response = client.post("/settings/limits", data={"limit": "1", "reserve": "2"})
    assert response.status_code == 400
    assert "<html" in response.text and "Расход за месяц" in response.text
    assert "Резерв не может быть больше лимита" in response.text
