import re
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from core import worker_status
from core.config import get_settings
from core.db.models import Channel, Extraction, Forecast, LlmUsage, Post, PromptSnapshot
from core.db.settings import get_setting, set_setting
from core.topics import DEFAULT_TOPICS, load_topics
from web.app import app
from web.deps import get_session
from web.routes.settings import (
    CALLS_LIMIT,
    SECTIONS,
    budget_overview,
    build_context,
    parse_peak_hours,
    parse_prices,
    purpose_label,
    step_rows,
)
from web.templating import worker_banner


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
        "digest_times",
        "confidence_scale",
        "roles",
        "schools",
        "sides",
        "topics",
    )
    return {k: get_setting(db, k) for k in keys}


def test_page_has_all_forms(client: TestClient, db: Session):
    html = client.get("/settings").text
    for action in (
        "limits",
        "digest-times",
        "confidence",
        "roles",
        "schools",
        "sides",
        "topics",
        "steps",
        "collection",
    ):
        assert f'hx-post="/settings/{action}"' in html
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
        ("100.01", "0", "не больше $100"),
        ("1000000", "0", "не больше $100"),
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


def test_prices_and_peak_moved_to_models_page(client: TestClient, db: Session):
    html = client.get("/settings").text
    assert 'href="/llm"' in html and "Цены и часы пик — в карточке модели" in html
    assert "sec-prices" not in html and "sec-peak" not in html
    assert 'name="peak_multiplier"' not in html
    assert "prices" not in SECTIONS and "peak" not in SECTIONS
    before = snapshot(db)
    prices = {"input": "0.2", "input_cached": "0.005", "output": "0.8", "peak_multiplier": "3"}
    assert client.post("/settings/prices", data=prices).status_code in (404, 405)
    assert client.post("/settings/peak", data={"hours": "1-4"}).status_code in (404, 405)
    assert snapshot(db) == before


def test_calls_table_shows_model(client: TestClient, db: Session):
    add_usage(db, model="some-model-x")
    html = client.get("/settings").text
    assert "<th>Модель</th>" in html
    assert "some-model-x" in html


def test_limit_upper_bound_is_accepted(client: TestClient, db: Session):
    response = client.post("/settings/limits", data={"limit": "100", "reserve": "8"})
    assert response.status_code == 200
    assert get_setting(db, "monthly_limit_usd") == 100


COLLECT_KEYS = ("poll_interval_minutes", "collect_concurrency", "request_pause_seconds")


def collect_snapshot(db: Session) -> dict:
    return {k: get_setting(db, k) for k in COLLECT_KEYS}


def test_collection_section_shows_current_values(client: TestClient, db: Session):
    set_setting(db, "request_pause_seconds", 1.5)
    db.commit()
    html = client.get("/settings").text
    assert 'hx-post="/settings/collection"' in html
    assert "Сбор из Telegram" in html
    assert 'name="poll" value="20"' in html
    assert 'name="concurrency" value="3"' in html
    assert 'name="pause" value="1.5"' in html


def test_collection_section_shows_reader_values_for_garbage(client: TestClient, db: Session):
    set_setting(db, "poll_interval_minutes", 2)
    set_setting(db, "collect_concurrency", 9)
    set_setting(db, "request_pause_seconds", "x")
    db.commit()
    html = client.get("/settings").text
    assert 'name="poll" value="5"' in html
    assert 'name="concurrency" value="5"' in html
    assert 'name="pause" value="1"' in html


def test_save_collection(client: TestClient, db: Session):
    response = client.post(
        "/settings/collection", data={"poll": "30", "concurrency": "2", "pause": "0,5"}
    )
    assert response.status_code == 200
    assert "Сохранено" in response.text
    assert collect_snapshot(db) == {
        "poll_interval_minutes": 30,
        "collect_concurrency": 2,
        "request_pause_seconds": 0.5,
    }


def test_save_collection_bounds_are_accepted(client: TestClient, db: Session):
    data = {"poll": "1440", "concurrency": "5", "pause": "30"}
    assert client.post("/settings/collection", data=data).status_code == 200
    assert collect_snapshot(db) == {
        "poll_interval_minutes": 1440,
        "collect_concurrency": 5,
        "request_pause_seconds": 30,
    }


def test_save_collection_htmx_returns_section_only(client: TestClient, db: Session):
    response = client.post(
        "/settings/collection", data={"poll": "15", "concurrency": "1", "pause": "2"}, headers=HX
    )
    assert response.status_code == 200
    assert response.text.lstrip().startswith('<section id="sec-collection">')
    assert "<html" not in response.text and "Сохранено" in response.text
    assert 'name="poll" value="15"' in response.text
    assert get_setting(db, "poll_interval_minutes") == 15


@pytest.mark.parametrize(
    ("poll", "concurrency", "pause", "text"),
    [
        ("4", "3", "1", "Опрос каналов — от 5 до 1440 мин."),
        ("1441", "3", "1", "Опрос каналов — от 5 до 1440 мин."),
        ("20.5", "3", "1", "«Опрос каналов»: ожидается целое число."),
        ("", "3", "1", "«Опрос каналов»: ожидается целое число."),
        ("20", "0", "1", "Каналов параллельно — от 1 до 5."),
        ("20", "6", "1", "Каналов параллельно — от 1 до 5."),
        ("20", "abc", "1", "«Каналов параллельно»: ожидается целое число."),
        ("20", "3", "0.4", "Пауза между запросами — от 0.5 до 30 с."),
        ("20", "3", "30.5", "Пауза между запросами — от 0.5 до 30 с."),
        ("20", "3", "nan", "«Пауза между запросами»: ожидается число."),
    ],
)
def test_collection_rejected(client: TestClient, db: Session, poll, concurrency, pause, text):
    before = collect_snapshot(db) | snapshot(db)
    data = {"poll": poll, "concurrency": concurrency, "pause": pause}
    response = client.post("/settings/collection", data=data, headers=HX)
    assert response.status_code == 400
    assert response.text.lstrip().startswith('<section id="sec-collection">')
    assert text in response.text
    assert collect_snapshot(db) | snapshot(db) == before


def test_collection_foreign_origin_is_rejected(client: TestClient, db: Session):
    before = collect_snapshot(db)
    response = client.post(
        "/settings/collection",
        data={"poll": "30", "concurrency": "2", "pause": "2"},
        headers={"Origin": "http://evil.example"},
    )
    assert response.status_code == 403
    assert collect_snapshot(db) == before


def test_channel_view_section_shows_default(client: TestClient, db: Session):
    html = client.get("/settings").text
    assert 'hx-post="/settings/channel-view"' in html
    assert "Взгляд автора: расписание" in html
    assert '<option value="1" selected>Пн</option>' in html
    assert '<option value="7">Вс</option>' in html
    assert 'name="time" value="06:00"' in html


@pytest.mark.parametrize(
    "garbage",
    ["x", {"weekday": 8, "time": "07:00"}, {"weekday": 3, "time": "25:00"}, {"weekday": True}],
)
def test_channel_view_section_shows_reader_values_for_garbage(
    client: TestClient, db: Session, garbage
):
    set_setting(db, "channel_view_schedule", garbage)
    db.commit()
    html = client.get("/settings").text
    assert '<option value="1" selected>Пн</option>' in html
    assert 'name="time" value="06:00"' in html


def test_save_channel_view(client: TestClient, db: Session):
    response = client.post("/settings/channel-view", data={"weekday": "5", "time": " 7:30 "})
    assert response.status_code == 200
    assert "Сохранено" in response.text
    assert get_setting(db, "channel_view_schedule") == {"weekday": 5, "time": "07:30"}
    assert '<option value="5" selected>Пт</option>' in response.text
    assert 'name="time" value="07:30"' in response.text


def test_save_channel_view_htmx_returns_section_only(client: TestClient, db: Session):
    response = client.post(
        "/settings/channel-view", data={"weekday": "7", "time": "23:59"}, headers=HX
    )
    assert response.status_code == 200
    assert response.text.lstrip().startswith('<section id="sec-channel_view">')
    assert "<html" not in response.text and "Сохранено" in response.text
    assert get_setting(db, "channel_view_schedule") == {"weekday": 7, "time": "23:59"}


@pytest.mark.parametrize(
    ("weekday", "time", "text"),
    [
        ("3", "24:00", "«24:00»: время должно быть в формате ЧЧ:ММ (00:00–23:59)."),
        ("3", "7", "«7»: время должно быть в формате ЧЧ:ММ (00:00–23:59)."),
        ("3", "", "время должно быть в формате ЧЧ:ММ"),
        ("0", "06:00", "«День недели»: выберите день от понедельника до воскресенья."),
        ("8", "06:00", "«День недели»: выберите день от понедельника до воскресенья."),
        ("", "06:00", "«День недели»: выберите день от понедельника до воскресенья."),
    ],
)
def test_channel_view_rejected(client: TestClient, db: Session, weekday, time, text):
    set_setting(db, "channel_view_schedule", {"weekday": 2, "time": "05:00"})
    db.commit()
    before = snapshot(db)
    response = client.post(
        "/settings/channel-view", data={"weekday": weekday, "time": time}, headers=HX
    )
    assert response.status_code == 400
    assert response.text.lstrip().startswith('<section id="sec-channel_view">')
    assert text in response.text
    assert f'name="time" value="{time}"' in response.text  # the rejected input is shown again
    assert get_setting(db, "channel_view_schedule") == {"weekday": 2, "time": "05:00"}
    assert snapshot(db) == before


def test_channel_view_foreign_origin_is_rejected(client: TestClient, db: Session):
    response = client.post(
        "/settings/channel-view",
        data={"weekday": "3", "time": "08:00"},
        headers={"Origin": "http://evil.example"},
    )
    assert response.status_code == 403
    assert get_setting(db, "channel_view_schedule") is None


def price_data(**override) -> dict:
    data = {"input": "0.15", "input_cached": "0.003", "output": "0.6", "peak_multiplier": "2"}
    return data | override


def test_parse_prices():
    data = price_data(input="0.2", input_cached="0.005", output="0,8", peak_multiplier="3")
    assert parse_prices(data) == {
        "llm_prices": {"input": 0.2, "input_cached": 0.005, "output": 0.8, "peak_multiplier": 3}
    }


def test_zero_cached_price_is_allowed():
    assert parse_prices(price_data(input_cached="0"))["llm_prices"]["input_cached"] == 0


@pytest.mark.parametrize(
    ("field", "value", "text"),
    [
        ("input", "-1", "больше нуля"),
        ("input", "0", "цена должна быть больше нуля"),
        ("output", "-0.1", "больше нуля"),
        ("output", "0", "цена должна быть больше нуля"),
        ("input_cached", "-0.001", "отрицательной"),
        ("input_cached", "x", "ожидается число"),
        ("peak_multiplier", "0.5", "не может быть меньше 1"),
    ],
)
def test_prices_rejected(field, value, text):
    with pytest.raises(ValueError, match=text):
        parse_prices(price_data(**{field: value}))


def test_parse_peak_hours():
    assert parse_peak_hours("6-10; 0-2, 12 – 24") == {"peak_hours_utc": [[0, 2], [6, 10], [12, 24]]}


def test_peak_hours_may_be_empty():
    assert parse_peak_hours(" ") == {"peak_hours_utc": []}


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
def test_peak_hours_rejected(hours, text):
    with pytest.raises(ValueError, match=text):
        parse_peak_hours(hours)


def test_adjacent_peak_intervals_allowed():
    assert parse_peak_hours("1-4, 4-6") == {"peak_hours_utc": [[1, 4], [4, 6]]}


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


def make_forecast(db: Session, level: int | None, probability: float | None) -> Forecast:
    channel = Channel(tg_id=7001 + (level or 0), username=f"cs{level}", status="active")
    db.add(channel)
    db.flush()
    post = Post(
        channel_id=channel.id,
        tg_msg_id=1,
        date=datetime.now(UTC),
        text="t",
        url="https://t.me/x/1",
        status="done",
    )
    db.add(post)
    db.add(PromptSnapshot(hash=f"cs-snap{level}", text="p"))
    db.flush()
    extraction = Extraction(
        post_id=post.id, snapshot_hash=f"cs-snap{level}", model="m", data={}, is_current=True
    )
    db.add(extraction)
    db.flush()
    forecast = Forecast(
        post_id=post.id,
        extraction_id=extraction.id,
        claim_local_id="c1",
        text="Прогноз",
        confidence_level=level,
        probability=probability,
    )
    db.add(forecast)
    db.commit()
    return forecast


def test_save_confidence_recomputes_forecast_probabilities(client: TestClient, db: Session):
    f3 = make_forecast(db, 3, 0.5)
    f6 = make_forecast(db, 6, 0.95)
    outside = make_forecast(db, 9, 0.4)
    empty = make_forecast(db, None, 0.4)
    response = client.post("/settings/confidence", data=confidence_data(p3="0.6", p6="0.99"))
    assert response.status_code == 200
    for row in (f3, f6, outside, empty):
        db.refresh(row)
    assert (f3.probability, f6.probability) == (0.6, 0.99)
    assert outside.probability is None and empty.probability is None


def test_confidence_rejected_keeps_forecast_probabilities(client: TestClient, db: Session):
    forecast = make_forecast(db, 3, 0.5)
    response = client.post("/settings/confidence", data=confidence_data(p3="0.6", p6="1.5"))
    assert response.status_code == 400
    db.refresh(forecast)
    assert forecast.probability == 0.5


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


BROKEN_VALUES = [
    ("confidence_scale", [{"probability": 0.5}]),
    ("confidence_scale", [{"level": 1}]),
    ("confidence_scale", [{"level": 2, "probability": "x"}]),
    ("confidence_scale", [1, 2]),
    ("confidence_scale", "x"),
]


@pytest.mark.parametrize(("key", "value"), BROKEN_VALUES)
def test_page_survives_broken_setting(client: TestClient, db: Session, key, value):
    set_setting(db, key, value)
    db.commit()
    response = client.get("/settings")
    assert response.status_code == 200
    assert "Шкала уверенности" in response.text


@pytest.mark.parametrize("value", [v for k, v in BROKEN_VALUES if k == "confidence_scale"])
def test_confidence_save_with_broken_scale_is_400(client: TestClient, db: Session, value):
    set_setting(db, "confidence_scale", value)
    db.commit()
    response = client.post("/settings/confidence", data=confidence_data())
    assert response.status_code == 400
    assert "Шкала уверенности" in response.text
    assert get_setting(db, "confidence_scale") == value


def test_confidence_save_uses_only_valid_rows(client: TestClient, db: Session):
    scale = [
        {"level": 1, "probability": 0.2, "hedges": "a"},
        {"probability": 0.5},
        "junk",
        {"level": 2, "probability": 0.6, "hedges": "b"},
    ]
    set_setting(db, "confidence_scale", scale)
    db.commit()
    response = client.post("/settings/confidence", data=confidence_data(p1="0.3", p2="0.7"))
    assert response.status_code == 200
    assert get_setting(db, "confidence_scale") == [
        {"level": 1, "probability": 0.3, "hedges": "a"},
        {"level": 2, "probability": 0.7, "hedges": "b"},
    ]


def test_save_roles_and_schools(client: TestClient, db: Session):
    response = client.post("/settings/roles", data={"text": " Аналитик \n\nРепортёр\nАналитик\r\n"})
    assert response.status_code == 200
    assert get_setting(db, "roles") == ["Аналитик", "Репортёр"]

    assert client.post("/settings/schools", data={"text": "реалисты\nлибералы"}).status_code == 200
    assert get_setting(db, "schools") == ["реалисты", "либералы"]
    assert client.post("/settings/schools", data={"text": ""}).status_code == 200
    assert get_setting(db, "schools") == []


def test_save_sides(client: TestClient, db: Session):
    response = client.post("/settings/sides", data={"text": " Запад \n\nВосток\nЗапад\r\n"})
    assert response.status_code == 200 and "Сохранено" in response.text
    assert get_setting(db, "sides") == ["Запад", "Восток"]

    htmx = client.post("/settings/sides", data={"text": "Юг"}, headers=HX)
    assert htmx.status_code == 200 and "Юг" in htmx.text
    assert get_setting(db, "sides") == ["Юг"]

    assert client.post("/settings/sides", data={"text": ""}).status_code == 200
    assert get_setting(db, "sides") == []


def test_too_long_side_rejected(client: TestClient, db: Session):
    before = snapshot(db)
    response = client.post("/settings/sides", data={"text": "я" * 101})
    assert response.status_code == 400
    assert snapshot(db) == before


def test_page_has_steps_section_with_flag_off(client: TestClient, db: Session):
    html = client.get("/settings").text
    assert 'id="sec-steps"' in html and "Платные шаги" in html
    assert re.search(r'<input type="checkbox" name="enabled" value="theses_enabled">', html)
    assert get_setting(db, "theses_enabled") is None


def test_save_steps_sets_and_clears_flag(client: TestClient, db: Session):
    response = client.post("/settings/steps", data={"enabled": ["theses_enabled"]})
    assert response.status_code == 200 and "Сохранено" in response.text
    assert get_setting(db, "theses_enabled") is True
    assert 'value="theses_enabled" checked' in client.get("/settings").text

    htmx = client.post("/settings/steps", data={}, headers=HX)
    assert htmx.status_code == 200 and 'id="sec-steps"' in htmx.text
    assert get_setting(db, "theses_enabled") is False
    assert "checked" not in htmx.text


def test_save_steps_ignores_unknown_keys(client: TestClient, db: Session):
    client.post("/settings/steps", data={"enabled": ["theses_enabled", "bogus_enabled"]})
    assert get_setting(db, "theses_enabled") is True
    assert get_setting(db, "bogus_enabled") is None


def test_steps_section_shows_spend_by_purpose(client: TestClient, db: Session):
    add_usage(db, purpose="theses", cost=0.25)
    add_usage(db, purpose="theses", cost=0.5)
    add_usage(db, purpose="digest", cost=3.0)
    add_usage(db, purpose="theses", cost=9.0, ts=datetime.now(UTC) - timedelta(days=62))
    add_usage(db, purpose="forecast_link", cost=1.5)
    add_usage(db, purpose="outcome_hint", cost=0.125)
    rows = step_rows(db)
    assert rows == [
        {
            "key": "theses_enabled",
            "label": "Тезисы",
            "purpose": "theses",
            "enabled": False,
            "spent": pytest.approx(0.75),
        },
        {
            "key": "forecast_link_enabled",
            "label": "Привязка прогнозов",
            "purpose": "forecast_link",
            "enabled": False,
            "spent": pytest.approx(1.5),
        },
        {
            "key": "outcome_hint_enabled",
            "label": "Подсказка исходов",
            "purpose": "outcome_hint",
            "enabled": False,
            "spent": pytest.approx(0.125),
        },
        {
            "key": "channel_view_enabled",
            "label": "Взгляд автора",
            "purpose": "channel_view",
            "enabled": False,
            "spent": pytest.approx(0.0),
        },
    ]
    html = client.post("/settings/steps", data={}, headers=HX).text
    assert "$0.7500" in html and "$1.50" in html and "$0.1250" in html


def test_forecast_link_toggle_is_off_by_default_and_saved(client: TestClient, db: Session):
    html = client.get("/settings").text
    assert re.search(r'<input type="checkbox" name="enabled" value="forecast_link_enabled">', html)
    assert get_setting(db, "forecast_link_enabled") is None

    client.post("/settings/steps", data={"enabled": ["forecast_link_enabled"]})
    assert get_setting(db, "forecast_link_enabled") is True
    assert get_setting(db, "theses_enabled") is False  # unchecked key is switched off
    assert 'value="forecast_link_enabled" checked' in client.get("/settings").text

    client.post("/settings/steps", data={"enabled": ["theses_enabled"]})
    assert get_setting(db, "forecast_link_enabled") is False


def test_outcome_hint_toggle_is_off_by_default_and_saved(client: TestClient, db: Session):
    html = client.get("/settings").text
    assert re.search(r'<input type="checkbox" name="enabled" value="outcome_hint_enabled">', html)
    assert "Подсказка исходов" in html
    assert get_setting(db, "outcome_hint_enabled") is None

    client.post("/settings/steps", data={"enabled": ["outcome_hint_enabled"]})
    assert get_setting(db, "outcome_hint_enabled") is True
    assert get_setting(db, "theses_enabled") is False
    assert 'value="outcome_hint_enabled" checked' in client.get("/settings").text

    client.post("/settings/steps", data={"enabled": ["theses_enabled"]})
    assert get_setting(db, "outcome_hint_enabled") is False


def test_channel_view_toggle_is_off_by_default_and_saved(client: TestClient, db: Session):
    html = client.get("/settings").text
    assert re.search(r'<input type="checkbox" name="enabled" value="channel_view_enabled">', html)
    assert "Взгляд автора" in html
    assert get_setting(db, "channel_view_enabled") is None

    client.post("/settings/steps", data={"enabled": ["channel_view_enabled"]})
    assert get_setting(db, "channel_view_enabled") is True
    assert get_setting(db, "theses_enabled") is False
    assert 'value="channel_view_enabled" checked' in client.get("/settings").text

    client.post("/settings/steps", data={"enabled": ["theses_enabled"]})
    assert get_setting(db, "channel_view_enabled") is False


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
    client.post("/settings/digest-times", data={"times": "bad"})
    assert get_setting(db, "monthly_limit_usd") == 30
    assert get_setting(db, "digest_times") == ["08:30", "19:00"]


def test_full_page_after_error_shows_message(client: TestClient, db: Session):
    response = client.post("/settings/limits", data={"limit": "1", "reserve": "2"})
    assert response.status_code == 400
    assert "<html" in response.text and "Расход за месяц" in response.text
    assert "Резерв не может быть больше лимита" in response.text


# --- system state block and the worker banner ---


def status_dict(ts: datetime, **kw) -> dict:
    base = {
        "ts": ts.isoformat(),
        "telegram": "ok",
        "deepseek": "ok",
        "bot": True,
        "urgent_chat": True,
        "digest_chat": True,
        "publish_chat": True,
        "posts_new": 7,
        "posts_error": 3,
        "last_error": None,
    }
    return base | kw


def put_status(db: Session, status: dict) -> None:
    set_setting(db, worker_status.SETTING_KEY, status)
    db.commit()


def test_system_block_without_status(client: TestClient, db: Session):
    text = client.get("/settings").text
    assert "Состояние системы" in text
    assert "Воркер ещё не записал состояние" in text


def test_system_block_shows_labels_and_hints(client: TestClient, db: Session):
    ts = datetime.now(UTC) - timedelta(minutes=1)
    error = {"step": "digest", "text": "что-то сломалось", "at": ts.isoformat()}
    put_status(
        db,
        status_dict(
            ts,
            telegram="no_account",
            deepseek="rejected",
            bot=False,
            publish_chat=False,
            last_error=error,
        ),
    )
    text = client.get("/settings").text
    assert "нет активного аккаунта" in text
    assert "ключ не принят" in text
    assert "Модели LLM" in text and "(/llm)" in text
    assert "Срочные уведомления" in text and "Уведомление о сводке" in text
    assert "Канал уведомлений" not in text
    assert "Постов в очереди" in text and ">7<" in text.replace(" ", "")
    assert "Постов с ошибкой" in text and ">3<" in text.replace(" ", "")
    assert "что-то сломалось" in text
    assert "Воркер ещё не записал состояние" not in text
    for name in ("BOT_TOKEN", "NOTIFY_CHAT_ID", "PUBLISH_CHAT_ID", "TG_API_ID", "TG_API_HASH"):
        assert name not in text


def hints_by_label(db: Session) -> dict:
    return {row["label"]: row["hint"] for row in build_context(db)["system"]["rows"]}


def test_hints_point_to_dev_section(client: TestClient, db: Session):
    put_status(
        db,
        status_dict(
            datetime.now(UTC),
            telegram="no_account",
            bot=False,
            urgent_chat=False,
            digest_chat=False,
            publish_chat=False,
        ),
    )
    hints = hints_by_label(db)
    assert set(hints) == {
        "Telegram",
        "LLM",
        "Бот",
        "Срочные уведомления",
        "Уведомление о сводке",
        "Канал публикации",
        "Ошибки подписки на каналы",
    }
    assert hints["LLM"] is None
    for label in ("Telegram", "Бот", "Срочные уведомления", "Уведомление о сводке"):
        assert "«Разработчик» (/dev)" in hints[label]
    assert "«Разработчик» (/dev)" in hints["Канал публикации"]
    assert "«Разработчик» (/dev)" in client.get("/settings").text


@pytest.mark.parametrize("code", ["no_account", "not_authorized", "secret_unreadable"])
def test_every_telegram_problem_has_label_and_dev_hint(db: Session, code):
    put_status(db, status_dict(datetime.now(UTC), telegram=code))
    row = build_context(db)["system"]["rows"][0]
    assert row["value"] == worker_status.TELEGRAM_LABELS[code]
    assert row["ok"] is False
    assert "(/dev)" in row["hint"]


def test_old_status_without_new_fields_shows_not_set(db: Session):
    status = status_dict(datetime.now(UTC))
    for key in ("urgent_chat", "digest_chat"):
        del status[key]
    status["notify_chat"] = True  # the old field is ignored
    put_status(db, status)
    rows = {r["label"]: r for r in build_context(db)["system"]["rows"]}
    assert rows["Срочные уведомления"]["value"] == "не задан"
    assert rows["Уведомление о сводке"]["value"] == "не задан"


def test_system_block_all_ok_has_no_hints(client: TestClient, db: Session):
    put_status(db, status_dict(datetime.now(UTC)))
    text = client.get("/settings").text
    assert "CHECKLIST" not in text
    assert "(/dev)" not in text
    assert "TG_API_ID" not in text


def test_system_block_never_shows_secret_values(client: TestClient, db: Session, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-secret-value-123")
    monkeypatch.setenv("BOT_TOKEN", "bot-secret-token-456")
    monkeypatch.setenv("NOTIFY_CHAT_ID", "-100777888")
    get_settings.cache_clear()
    try:
        put_status(db, status_dict(datetime.now(UTC)))
        text = client.get("/settings").text
    finally:
        get_settings.cache_clear()
    for secret in ("sk-secret-value-123", "bot-secret-token-456", "-100777888"):
        assert secret not in text


def test_worker_banner_for_stale_status(client: TestClient, db: Session):
    put_status(db, status_dict(datetime.now(UTC) - timedelta(minutes=6)))
    for path in ("/settings", "/channels", "/"):
        assert "Воркер не работает" in client.get(path).text
    assert "Воркер не работает" in worker_banner()


def test_worker_banner_without_status(client: TestClient, db: Session):
    text = client.get("/settings").text
    assert "Воркер не работает" in text
    assert "ещё не записал состояние" in worker_banner()


def test_worker_banner_hidden_for_fresh_status(client: TestClient, db: Session):
    put_status(db, status_dict(datetime.now(UTC) - timedelta(minutes=4)))
    assert worker_banner() is None
    assert "Воркер не работает" not in client.get("/settings").text


def test_worker_banner_with_broken_timestamp(client: TestClient, db: Session):
    put_status(db, status_dict(datetime.now(UTC)) | {"ts": "not a date"})
    assert "Воркер не работает" in worker_banner()
    assert client.get("/settings").status_code == 200


def test_worker_banner_database_error_does_not_break_page(client: TestClient, monkeypatch, caplog):
    def broken():
        raise RuntimeError("db is down")

    monkeypatch.setattr("web.templating.session_factory", broken)
    assert worker_banner() is None
    response = client.get("/digests")
    assert response.status_code == 200
    assert "Воркер не работает" not in response.text
    assert "Cannot read the worker status" in caplog.text


def key_row(db: Session) -> dict | None:
    rows = {r["label"]: r for r in build_context(db)["system"]["rows"]}
    return rows.get("Ключ шифрования секретов")


def test_system_block_warns_about_fallback_secrets_key(client: TestClient, db: Session):
    put_status(db, status_dict(datetime.now(UTC), secrets_key_fallback=True))
    row = key_row(db)
    assert row["tone"] == "warn"
    assert "запасной (из POSTGRES_PASSWORD)" in row["value"]
    assert "задайте SECRETS_KEY и выполните перешифрование" in row["value"]
    text = client.get("/settings").text
    assert "Ключ шифрования секретов" in text
    assert "запасной (из POSTGRES_PASSWORD)" in text


def test_system_block_explicit_secrets_key_is_set(client: TestClient, db: Session):
    put_status(db, status_dict(datetime.now(UTC), secrets_key_fallback=False))
    row = key_row(db)
    assert row["value"] == "задан" and row["ok"] is True
    assert "запасной" not in client.get("/settings").text


def disk_rows(db: Session) -> dict:
    rows = {r["label"]: r for r in build_context(db)["system"]["rows"]}
    return {k: rows.get(k) for k in ("Диск", "Размер базы")}


def test_system_block_shows_disk_and_db_size(client: TestClient, db: Session):
    put_status(
        db,
        status_dict(
            datetime.now(UTC), disk_free_pct=42.5, disk_free_gb=17.3, db_size_bytes=250 * 1024**2
        ),
    )
    rows = disk_rows(db)
    assert rows["Диск"]["value"] == "свободно 42.5% (17.3 ГБ)"
    assert rows["Диск"]["ok"] is True and rows["Диск"]["tone"] is None
    assert rows["Размер базы"]["value"] == "250 МБ" and rows["Размер базы"]["tone"] == "plain"
    text = client.get("/settings").text
    assert "Диск" in text and "свободно 42.5% (17.3 ГБ)" in text
    assert "Размер базы" in text and "250 МБ" in text


def test_system_block_db_size_in_gb(db: Session):
    put_status(db, status_dict(datetime.now(UTC), db_size_bytes=3 * 1024**3))
    assert disk_rows(db)["Размер базы"]["value"] == "3.0 ГБ"


@pytest.mark.parametrize(("pct", "warn"), [(14.9, True), (15.0, False)])
def test_system_block_disk_warns_below_15_percent(
    client: TestClient, db: Session, pct: float, warn: bool
):
    put_status(db, status_dict(datetime.now(UTC), disk_free_pct=pct, disk_free_gb=3.0))
    row = disk_rows(db)["Диск"]
    assert (row["tone"] == "warn") is warn
    assert row["ok"] is (not warn)
    assert ("внимание" in client.get("/settings").text) is warn


def test_old_status_and_failed_measurements_have_no_disk_rows(client: TestClient, db: Session):
    put_status(db, status_dict(datetime.now(UTC)))
    assert disk_rows(db) == {"Диск": None, "Размер базы": None}
    put_status(
        db,
        status_dict(datetime.now(UTC), disk_free_pct=None, disk_free_gb=None, db_size_bytes=None),
    )
    assert disk_rows(db) == {"Диск": None, "Размер базы": None}
    assert "Размер базы" not in client.get("/settings").text


def test_old_status_without_secrets_key_field_has_no_key_row(client: TestClient, db: Session):
    put_status(db, status_dict(datetime.now(UTC)))
    assert key_row(db) is None
    assert "Ключ шифрования секретов" not in client.get("/settings").text


def expired_row(db: Session) -> dict | None:
    rows = {r["label"]: r for r in build_context(db)["system"]["rows"]}
    return rows.get("Посты без сводки за 7 дней")


def test_system_block_warns_about_posts_expired_without_digest(client: TestClient, db: Session):
    put_status(db, status_dict(datetime.now(UTC), digest_expired_7d=4))
    row = expired_row(db)
    assert row["value"] == "4" and row["tone"] == "warn" and row["ok"] is False
    text = client.get("/settings").text
    assert "Посты без сводки за 7 дней" in text and "внимание" in text


def test_system_block_zero_expired_posts_is_ok(client: TestClient, db: Session):
    put_status(db, status_dict(datetime.now(UTC), digest_expired_7d=0))
    row = expired_row(db)
    assert row["value"] == "0" and row["tone"] is None and row["ok"] is True


def test_old_status_without_expired_field_has_no_expired_row(client: TestClient, db: Session):
    put_status(db, status_dict(datetime.now(UTC)))
    assert expired_row(db) is None
    assert "Посты без сводки за 7 дней" not in client.get("/settings").text


def subscription_row(db: Session) -> dict | None:
    rows = {r["label"]: r for r in build_context(db)["system"]["rows"]}
    return rows.get("Ошибки подписки на каналы")


def test_system_block_subscription_errors_none_is_ok(client: TestClient, db: Session):
    put_status(db, status_dict(datetime.now(UTC)))
    db.add(Channel(username="fine", status="active", subscription="joined"))
    db.commit()
    row = subscription_row(db)
    assert row["value"] == "0" and row["tone"] is None and row["ok"] is True


def test_system_block_counts_subscription_errors_live(client: TestClient, db: Session):
    # the status has no such field: the row is a live query and appears for an old status too
    put_status(db, status_dict(datetime.now(UTC)))
    db.add_all(
        [
            Channel(username="a", status="active", subscription="error", subscription_error="x"),
            Channel(username=None, status="new", subscription="error", subscription_error="y"),
            Channel(username="b", status="active", subscription="joined"),
        ]
    )
    db.commit()
    row = subscription_row(db)
    assert row["value"].startswith("2 ") and "«Каналы» (/channels)" in row["value"]
    assert row["tone"] == "warn" and row["ok"] is False
    text = client.get("/settings").text
    assert "Ошибки подписки на каналы" in text and "внимание" in text
    assert "(/channels)" in text


# --- topics ---


def topics_data(titles: dict[str, str] | None = None, hints: dict[str, str] | None = None, **new):
    """Form of the topics section: one `code`/`title`/`hint` triple per saved topic."""
    topics = DEFAULT_TOPICS
    titles, hints = titles or {}, hints or {}
    return {
        "code": [t["code"] for t in topics],
        "title": [titles.get(t["code"], t["title"]) for t in topics],
        "hint": [hints.get(t["code"], t["hint"]) for t in topics],
        "new_code": new.get("code", ""),
        "new_title": new.get("title", ""),
        "new_hint": new.get("hint", ""),
    }


def test_topics_form_shows_current_topics(client: TestClient, db: Session):
    html = client.get("/settings").text
    assert 'hx-post="/settings/topics"' in html
    assert "<code>sanctions_trade</code>" in html
    assert 'value="Санкции и торговля"' in html


def test_topics_edit_title_and_hint_keeps_codes(client: TestClient, db: Session):
    data = topics_data({"politics": "Власть"}, {"politics": "выборы и правительства"})
    response = client.post("/settings/topics", data=data)
    assert response.status_code == 200
    saved = get_setting(db, "topics")
    assert [t["code"] for t in saved] == [t["code"] for t in DEFAULT_TOPICS]
    politics = next(t for t in saved if t["code"] == "politics")
    assert politics == {"code": "politics", "title": "Власть", "hint": "выборы и правительства"}
    assert load_topics(db) == saved


def test_topics_add_new_topic(client: TestClient, db: Session):
    data = topics_data(code="climate", title=" Климат ", hint="выбросы и  погода")
    response = client.post("/settings/topics", data=data)
    assert response.status_code == 200
    saved = get_setting(db, "topics")
    assert len(saved) == len(DEFAULT_TOPICS) + 1
    assert saved[-1] == {"code": "climate", "title": "Климат", "hint": "выбросы и погода"}
    assert 'value="Климат"' in client.get("/settings").text


@pytest.mark.parametrize(
    ("new", "text"),
    [
        ({"code": "politics", "title": "Дубль"}, "уже есть"),
        ({"code": "Bad-Code", "title": "Тема"}, "Код новой темы"),
        ({"code": "", "title": "Тема без кода"}, "Код новой темы"),
        ({"code": "x", "title": "Тема"}, "Код новой темы"),
        ({"code": "climate", "title": "  "}, "название обязательно"),
        ({"code": "climate", "title": "я" * 101}, "длиннее"),
        ({"code": "climate", "title": "Климат", "hint": "я" * 101}, "длиннее"),
    ],
)
def test_topics_bad_new_topic_is_400(client: TestClient, db: Session, new, text):
    before = get_setting(db, "topics")
    response = client.post("/settings/topics", data=topics_data(**new))
    assert response.status_code == 400
    assert text in response.text
    assert get_setting(db, "topics") == before


def test_topics_empty_title_of_existing_is_400(client: TestClient, db: Session):
    before = get_setting(db, "topics")
    response = client.post("/settings/topics", data=topics_data({"other": " "}))
    assert response.status_code == 400
    assert "название обязательно" in response.text
    assert get_setting(db, "topics") == before


def test_topics_cannot_be_removed_or_renamed(client: TestClient, db: Session):
    # A forged request without some topics and with an unknown code.
    data = topics_data({"politics": "Власть"})
    data["code"] = ["politics", "ghost"]
    data["title"] = ["Власть", "Призрак"]
    data["hint"] = ["h", "g"]
    assert client.post("/settings/topics", data=data).status_code == 200
    saved = get_setting(db, "topics")
    assert [t["code"] for t in saved] == [t["code"] for t in DEFAULT_TOPICS]
    by_code = {t["code"]: t for t in saved}
    assert by_code["politics"]["title"] == "Власть"
    assert by_code["other"]["title"] == "Другое"


def test_topics_error_keeps_input_in_form(client: TestClient, db: Session):
    response = client.post("/settings/topics", data=topics_data(code="climate", title=" "))
    assert response.status_code == 400
    assert 'name="new_code" value="climate"' in response.text
