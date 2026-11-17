from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, date, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from core.db.models import Channel, MetricValue, Post
from core.metrics.aggregate import (
    LIST_TOP,
    aggregate_months,
    aggregate_rows,
    channel_charts,
    chartable,
    compare_channels,
    compare_chart,
    month_key,
    monthly,
)
from core.metrics.store import create_metric, update_metric
from web.app import app
from web.deps import get_session


def make_channel(db: Session, tg_id: int) -> Channel:
    channel = Channel(tg_id=tg_id, username=f"agg{tg_id}", title=f"Канал {tg_id}", status="active")
    db.add(channel)
    db.flush()
    return channel


def make_post(db: Session, channel: Channel, n: int, date: datetime) -> Post:
    post = Post(channel_id=channel.id, tg_msg_id=n, date=date, text="текст", status="done")
    db.add(post)
    db.flush()
    return post


def make_metric(db: Session, code: str, type_: str, params=None, **kw):
    return create_metric(
        db,
        code=f"agg_{code}",  # the prefix avoids the codes of the seeded starter metrics
        name=kw.pop("name", code),
        instruction="Инструкция",
        type=type_,
        params=params or {},
        **kw,
    )


def put(db: Session, post: Post, metric, value, version=None) -> None:
    db.add(
        MetricValue(
            post_id=post.id,
            metric_id=metric.id,
            metric_version=version if version is not None else metric.version,
            value=value,
        )
    )
    db.flush()


def d(month: int, day: int = 15, year: int = 2026) -> datetime:
    return datetime(year, month, day, 12, tzinfo=UTC)


# --- Pure part ---


def test_chartable_types():
    assert [chartable(t) for t in ("number", "scale", "boolean", "choice", "list", "text")] == [
        True,
        True,
        True,
        True,
        True,
        False,
    ]


def test_month_key_is_utc():
    # 23:30 UTC on Oct 31 is already Nov 1 in Tbilisi, but the month key stays UTC.
    assert month_key(datetime(2026, 10, 31, 23, 30, tzinfo=UTC)) == "2026-10"
    assert month_key(datetime(2026, 11, 1, 0, 0, tzinfo=UTC)) == "2026-11"


def test_aggregate_number_skips_wrong_shapes():
    rows = [(d(10), 1), (d(10), 2.0), (d(10), True), (d(10), "x"), (d(11), 5)]
    assert aggregate_months("number", {}, rows) == [
        {"month": "2026-10", "n": 2, "avg": 1.5},
        {"month": "2026-11", "n": 1, "avg": 5.0},
    ]


def test_aggregate_text_is_empty():
    assert aggregate_months("text", {}, [(d(10), "слова")]) == []


# --- Aggregation over the database, per type ---


def test_monthly_scale_average_sorted_by_month(db: Session):
    ch = make_channel(db, 1)
    m = make_metric(db, "tone", "scale", {"min": -2, "max": 2})
    for n, (moment, value) in enumerate([(d(11), 2), (d(10), -2), (d(10), 1), (d(10), 0)], 1):
        put(db, make_post(db, ch, n, moment), m, value)
    assert monthly(db, ch.id, m) == [
        {"month": "2026-10", "n": 3, "avg": -1 / 3},
        {"month": "2026-11", "n": 1, "avg": 2.0},
    ]


def test_monthly_number_average(db: Session):
    ch = make_channel(db, 1)
    m = make_metric(db, "price", "number")
    put(db, make_post(db, ch, 1, d(10)), m, 10)
    put(db, make_post(db, ch, 2, d(10)), m, 11.5)
    assert monthly(db, ch.id, m) == [{"month": "2026-10", "n": 2, "avg": 10.75}]


def test_monthly_boolean_share(db: Session):
    ch = make_channel(db, 1)
    m = make_metric(db, "source", "boolean")
    for n, value in enumerate([True, False, True, True], 1):
        put(db, make_post(db, ch, n, d(10)), m, value)
    put(db, make_post(db, ch, 9, d(11)), m, False)
    assert monthly(db, ch.id, m) == [
        {"month": "2026-10", "n": 4, "share": 0.75},
        {"month": "2026-11", "n": 1, "share": 0.0},
    ]


def test_monthly_choice_shares_cover_every_option(db: Session):
    ch = make_channel(db, 1)
    m = make_metric(db, "arg", "choice", {"options": ["факты", "мнение", "эмоции"]})
    for n, value in enumerate(["факты", "факты", "мнение", "факты"], 1):
        put(db, make_post(db, ch, n, d(10)), m, value)
    [row] = monthly(db, ch.id, m)
    assert row["n"] == 4
    assert row["shares"] == {"факты": 0.75, "мнение": 0.25, "эмоции": 0.0}


def test_monthly_choice_ignores_unknown_option(db: Session):
    ch = make_channel(db, 1)
    m = make_metric(db, "arg", "choice", {"options": ["a", "b"]})
    put(db, make_post(db, ch, 1, d(10)), m, "a")
    put(db, make_post(db, ch, 2, d(10)), m, "zzz")
    assert monthly(db, ch.id, m) == [{"month": "2026-10", "n": 1, "shares": {"a": 1.0, "b": 0.0}}]


def test_monthly_list_counts_mentions(db: Session):
    ch = make_channel(db, 1)
    m = make_metric(db, "needs", "list")
    put(db, make_post(db, ch, 1, d(10)), m, ["Китай: уголь", "Индия: газ"])
    put(db, make_post(db, ch, 2, d(10)), m, ["Китай: уголь"])
    put(db, make_post(db, ch, 3, d(11)), m, ["Индия: газ"])
    assert monthly(db, ch.id, m) == [
        {"month": "2026-10", "n": 2, "counts": {"Китай: уголь": 2, "Индия: газ": 1}},
        {"month": "2026-11", "n": 1, "counts": {"Индия: газ": 1}},
    ]


def test_monthly_list_keeps_top_ten_of_the_period(db: Session):
    ch = make_channel(db, 1)
    m = make_metric(db, "needs", "list")
    # item00 is mentioned 12 times, item01 11 times, ... item11 once: item10, item11 drop out.
    n = 0
    for i in range(12):
        for _ in range(12 - i):
            n += 1
            put(db, make_post(db, ch, n, d(10 + i % 2)), m, [f"item{i:02d}"])
    rows = monthly(db, ch.id, m)
    shown = {item for row in rows for item in row["counts"]}
    assert shown == {f"item{i:02d}" for i in range(LIST_TOP)}


def test_monthly_text_is_not_charted(db: Session):
    ch = make_channel(db, 1)
    m = make_metric(db, "note", "text")
    put(db, make_post(db, ch, 1, d(10)), m, "пояснение")
    assert monthly(db, ch.id, m) == []


def test_monthly_filters_by_current_version(db: Session):
    ch = make_channel(db, 1)
    m = make_metric(db, "tone", "scale", {"min": -2, "max": 2})
    old = make_post(db, ch, 1, d(10))
    put(db, old, m, -2)
    update_metric(db, m, instruction="Новая инструкция")
    assert m.version == 2
    assert monthly(db, ch.id, m) == []  # nothing of version 2 yet
    put(db, old, m, 2)
    put(db, make_post(db, ch, 2, d(10)), m, 1)
    assert monthly(db, ch.id, m) == [{"month": "2026-10", "n": 2, "avg": 1.5}]


def test_monthly_filters_by_channel_and_since(db: Session):
    ch, other = make_channel(db, 1), make_channel(db, 2)
    m = make_metric(db, "tone", "scale", {"min": -2, "max": 2})
    put(db, make_post(db, ch, 1, d(9)), m, 2)
    put(db, make_post(db, ch, 2, d(10)), m, -1)
    put(db, make_post(db, other, 1, d(10)), m, 2)
    assert monthly(db, ch.id, m) == [
        {"month": "2026-09", "n": 1, "avg": 2.0},
        {"month": "2026-10", "n": 1, "avg": -1.0},
    ]
    assert monthly(db, ch.id, m, since=d(10, 1)) == [{"month": "2026-10", "n": 1, "avg": -1.0}]


# --- channel_charts ---


def test_channel_charts_one_per_metric_with_values(db: Session):
    ch = make_channel(db, 1)
    tone = make_metric(db, "tone", "scale", {"min": -2, "max": 2}, name="Тон")
    source = make_metric(db, "src", "boolean", name="Первоисточник")
    arg = make_metric(db, "arg", "choice", {"options": ["факты", "мнение"]}, name="Аргументация")
    needs = make_metric(db, "needs", "list", name="Потребности")
    note = make_metric(db, "note", "text", name="Заметка")
    empty = make_metric(db, "empty", "boolean", name="Без значений")
    post = make_post(db, ch, 1, d(10))
    put(db, post, tone, 1)
    put(db, post, source, True)
    put(db, post, arg, "факты")
    put(db, post, needs, ["Китай: уголь"])
    put(db, post, note, "текст")
    assert empty.status == "draft"  # a draft metric still gets a chart when it has values

    charts = {c["name"]: c for c in channel_charts(db, ch.id)}
    assert set(charts) == {"Тон", "Первоисточник", "Аргументация", "Потребности"}
    assert charts["Тон"]["kind"] == "line"
    assert charts["Тон"]["series"] == [{"name": "Среднее", "data": [1.0]}]
    assert charts["Первоисточник"]["series"][0]["data"] == [100.0]
    assert charts["Аргументация"]["kind"] == "bar"
    assert charts["Аргументация"]["series"] == [
        {"name": "факты", "data": [100.0]},
        {"name": "мнение", "data": [0.0]},
    ]
    assert charts["Потребности"]["series"] == [{"name": "Китай: уголь", "data": [1]}]
    assert charts["Тон"]["months"] == ["2026-10"] and charts["Тон"]["n"] == [1]


def test_channel_charts_use_current_version_and_this_channel(db: Session):
    ch, other = make_channel(db, 1), make_channel(db, 2)
    m = make_metric(db, "tone", "scale", {"min": -2, "max": 2})
    post, foreign = make_post(db, ch, 1, d(10)), make_post(db, other, 1, d(10))
    put(db, post, m, -2)
    put(db, foreign, m, 2)
    update_metric(db, m, instruction="Новая")
    assert channel_charts(db, ch.id) == []  # the only value belongs to version 1
    put(db, post, m, 1)
    [chart] = channel_charts(db, ch.id)
    assert chart["series"][0]["data"] == [1.0]


# --- aggregate_rows ---


def test_aggregate_rows_per_type():
    assert aggregate_rows("number", {}, [1, 2.0, True, "x"]) == {"n": 2, "avg": 1.5}
    assert aggregate_rows("boolean", {}, [True, False, True, 1]) == {"n": 3, "share": 2 / 3}
    assert aggregate_rows("choice", {"options": ["a", "b"]}, ["a", "b", "a", "z"]) == {
        "n": 3,
        "shares": {"a": 2 / 3, "b": 1 / 3},
    }
    assert aggregate_rows("list", {}, [["x", "y"], ["x"], [], "bad"]) == {
        "n": 2,
        "counts": {"x": 2, "y": 1},
    }


def test_aggregate_rows_empty_or_text_is_none():
    assert aggregate_rows("number", {}, []) is None
    assert aggregate_rows("number", {}, ["x", None]) is None
    assert aggregate_rows("text", {}, ["слова"]) is None


# --- compare_channels ---


def named_channel(db: Session, tg_id: int, title: str | None, username: str | None = None):
    channel = Channel(tg_id=tg_id, username=username, title=title, status="active")
    db.add(channel)
    db.flush()
    return channel


def test_compare_channels_averages_posts_and_sorting(db: Session):
    b = named_channel(db, 1, "Бета")
    a = named_channel(db, 2, "Альфа")
    big = named_channel(db, 3, "Яблоко")
    m = make_metric(db, "tone", "scale", {"min": -2, "max": 2})
    n = 0
    for channel, values in ((b, [2, 0]), (a, [-2, 0]), (big, [1, 1, 1])):
        for value in values:
            n += 1
            put(db, make_post(db, channel, n, d(10)), m, value)
    rows = compare_channels(db, m, None, None)
    # Most posts first, then by title.
    assert [r["title"] for r in rows] == ["Яблоко", "Альфа", "Бета"]
    assert [(r["posts"], r["n"], r["avg"]) for r in rows] == [
        (3, 3, 1.0),
        (2, 2, -1.0),
        (2, 2, 1.0),
    ]
    assert rows[0]["channel_id"] == big.id and rows[0]["username"] is None


def test_compare_channels_name_falls_back_to_username(db: Session):
    ch = named_channel(db, 1, None, "someone")
    m = make_metric(db, "src", "boolean")
    put(db, make_post(db, ch, 1, d(10)), m, True)
    [row] = compare_channels(db, m, None, None)
    assert row["name"] == "someone" and row["share"] == 1.0


def test_compare_channels_period_is_inclusive_by_utc_date(db: Session):
    ch = named_channel(db, 1, "Канал")
    m = make_metric(db, "tone", "scale", {"min": -2, "max": 2})
    edges = [
        (datetime(2026, 10, 9, 23, 59, tzinfo=UTC), -2),
        (datetime(2026, 10, 10, 0, 0, tzinfo=UTC), 0),
        (datetime(2026, 10, 20, 23, 59, tzinfo=UTC), 2),
        (datetime(2026, 10, 21, 0, 0, tzinfo=UTC), -2),
    ]
    for n, (moment, value) in enumerate(edges, 1):
        put(db, make_post(db, ch, n, moment), m, value)
    [row] = compare_channels(db, m, date(2026, 10, 10), date(2026, 10, 20))
    assert (row["posts"], row["avg"]) == (2, 1.0)
    [row] = compare_channels(db, m, date(2026, 10, 10), None)
    assert row["posts"] == 3
    [row] = compare_channels(db, m, None, date(2026, 10, 10))
    assert row["posts"] == 2
    assert compare_channels(db, m, date(2026, 11, 1), date(2026, 11, 2)) == []


def test_compare_channels_skips_channels_without_values_in_period(db: Session):
    ch, quiet = named_channel(db, 1, "Есть"), named_channel(db, 2, "Нет")
    m = make_metric(db, "src", "boolean")
    put(db, make_post(db, ch, 1, d(10)), m, False)
    put(db, make_post(db, quiet, 1, d(8)), m, True)
    rows = compare_channels(db, m, date(2026, 10, 1), date(2026, 10, 31))
    assert [r["channel_id"] for r in rows] == [ch.id]


def test_compare_channels_uses_current_version(db: Session):
    ch = named_channel(db, 1, "Канал")
    m = make_metric(db, "tone", "scale", {"min": -2, "max": 2})
    old = make_post(db, ch, 1, d(10))
    put(db, old, m, -2)
    update_metric(db, m, instruction="Новая")
    assert compare_channels(db, m, None, None) == []
    put(db, old, m, 1)
    [row] = compare_channels(db, m, None, None)
    assert (row["posts"], row["avg"]) == (1, 1.0)


def test_compare_channels_choice_and_list(db: Session):
    ch, other = named_channel(db, 1, "А"), named_channel(db, 2, "Б")
    arg = make_metric(db, "arg", "choice", {"options": ["факты", "мнение"]})
    put(db, make_post(db, ch, 1, d(10)), arg, "факты")
    put(db, make_post(db, ch, 2, d(10)), arg, "мнение")
    put(db, make_post(db, other, 1, d(10)), arg, "мнение")
    rows = {r["title"]: r for r in compare_channels(db, arg, None, None)}
    assert rows["А"]["shares"] == {"факты": 0.5, "мнение": 0.5}
    assert rows["Б"]["shares"] == {"факты": 0.0, "мнение": 1.0}

    needs = make_metric(db, "needs", "list")
    put(db, make_post(db, ch, 3, d(10)), needs, ["Китай: уголь", "Индия: газ"])
    put(db, make_post(db, ch, 4, d(10)), needs, ["Китай: уголь"])
    [row] = compare_channels(db, needs, None, None)
    assert row["counts"] == {"Китай: уголь": 2, "Индия: газ": 1}


def test_compare_channels_list_keeps_top_ten_per_channel(db: Session):
    ch = named_channel(db, 1, "Канал")
    m = make_metric(db, "needs", "list")
    for n in range(1, 13):
        put(db, make_post(db, ch, n, d(10)), m, [f"item{i:02d}" for i in range(n)])
    [row] = compare_channels(db, m, None, None)
    assert len(row["counts"]) == LIST_TOP and "item00" in row["counts"]


def test_compare_channels_text_is_not_compared(db: Session):
    ch = named_channel(db, 1, "Канал")
    m = make_metric(db, "note", "text")
    put(db, make_post(db, ch, 1, d(10)), m, "пояснение")
    assert compare_channels(db, m, None, None) == []


def test_compare_chart_per_type(db: Session):
    a, b = named_channel(db, 1, "А"), named_channel(db, 2, "Б")
    src = make_metric(db, "src", "boolean")
    put(db, make_post(db, a, 1, d(10)), src, True)
    put(db, make_post(db, a, 2, d(10)), src, False)
    put(db, make_post(db, b, 1, d(10)), src, True)
    chart = compare_chart(src, compare_channels(db, src, None, None))
    assert chart["channels"] == ["А", "Б"] and chart["n"] == [2, 1]
    assert chart["series"] == [{"name": "Доля «да», %", "data": [50.0, 100.0]}]
    assert chart["stacked"] is False

    arg = make_metric(db, "arg", "choice", {"options": ["x", "y"]})
    put(db, make_post(db, a, 3, d(10)), arg, "x")
    chart = compare_chart(arg, compare_channels(db, arg, None, None))
    assert chart["stacked"] is True
    assert chart["series"] == [{"name": "x", "data": [100.0]}, {"name": "y", "data": [0.0]}]

    needs = make_metric(db, "needs", "list")
    put(db, make_post(db, a, 4, d(10)), needs, ["p", "q"])
    put(db, make_post(db, a, 5, d(10)), needs, ["p"])
    put(db, make_post(db, b, 2, d(10)), needs, ["q"])
    chart = compare_chart(needs, compare_channels(db, needs, None, None))
    assert chart["channels"] == ["А", "Б"]
    assert chart["series"] == [{"name": "p", "data": [2, 0]}, {"name": "q", "data": [1, 1]}]
    assert compare_chart(needs, []) is None


# --- Pages ---


@pytest.fixture
def client(db: Session, monkeypatch) -> Iterator[TestClient]:
    monkeypatch.setattr("web.templating.session_factory", lambda: nullcontext(db))
    app.dependency_overrides[get_session] = lambda: db
    yield TestClient(app, follow_redirects=False)
    app.dependency_overrides.clear()


def test_channel_page_draws_charts_only_when_there_are_values(client, db: Session):
    ch = make_channel(db, 1)
    post = make_post(db, ch, 1, d(10))
    page = client.get(f"/channels/{ch.id}")
    assert page.status_code == 200
    assert "echarts" not in page.text and "<h2>Метрики</h2>" not in page.text

    m = make_metric(db, "tone", "scale", {"min": -2, "max": 2}, name="Тон поста")
    put(db, post, m, 2)
    db.commit()
    page = client.get(f"/channels/{ch.id}")
    assert "/static/echarts.min.js" in page.text
    assert "<h3>Тон поста</h3>" in page.text
    assert 'id="metric-chart-0"' in page.text
    assert "https://" not in page.text.split("echarts.min.js")[0].rsplit("<script", 1)[-1]


def test_extraction_block_lists_current_metric_values(client, db: Session):
    ch = make_channel(db, 1)
    post = make_post(db, ch, 1, d(10))
    boolean = make_metric(db, "src", "boolean", name="Есть первоисточник")
    needs = make_metric(db, "needs", "list", name="Потребности стран")
    tone = make_metric(db, "tone", "scale", {"min": -2, "max": 2}, name="Тон")
    put(db, post, boolean, True)
    put(db, post, needs, ["Китай: уголь", "Индия: газ"])
    put(db, post, tone, -2)
    update_metric(db, tone, instruction="Новая")  # the old value is no longer shown
    db.commit()
    html = client.get(f"/posts/{post.id}/extraction").text
    assert "<h4>Метрики</h4>" in html
    assert "Есть первоисточник: <b>да</b>" in html
    assert "Потребности стран: <b>Китай: уголь, Индия: газ</b>" in html
    assert "Тон:" not in html


def test_extraction_block_without_metric_values_has_no_section(client, db: Session):
    ch = make_channel(db, 1)
    post = make_post(db, ch, 1, d(10))
    db.commit()
    assert "<h4>Метрики</h4>" not in client.get(f"/posts/{post.id}/extraction").text


# --- Comparison on the metric page ---


def test_metric_page_compares_channels(client, db: Session):
    a, b = named_channel(db, 1, "Альфа"), named_channel(db, 2, "Бета")
    m = make_metric(db, "src", "boolean", name="Первоисточник")
    page = client.get(f"/metrics/{m.id}")
    assert page.status_code == 200
    assert "Нет значений за период." in page.text
    assert "/static/echarts.min.js" not in page.text

    put(db, make_post(db, a, 1, d(10)), m, True)
    put(db, make_post(db, a, 2, d(10)), m, False)
    put(db, make_post(db, b, 1, d(11)), m, True)
    db.commit()
    page = client.get(f"/metrics/{m.id}")
    assert "Нет значений за период." not in page.text
    assert "/static/echarts.min.js" in page.text and 'id="compare-chart"' in page.text
    assert "50% «да»" in page.text and "100% «да»" in page.text
    assert page.text.index("Альфа") < page.text.index("Бета")  # more posts first

    page = client.get(f"/metrics/{m.id}?date_from=2026-11-01&date_to=")
    assert page.status_code == 200
    assert "Альфа</a>" not in page.text and "Бета</a>" in page.text
    assert 'name="date_from" value="2026-11-01"' in page.text


def test_metric_page_period_with_no_values(client, db: Session):
    ch = named_channel(db, 1, "Альфа")
    m = make_metric(db, "src", "boolean")
    put(db, make_post(db, ch, 1, d(10)), m, True)
    db.commit()
    page = client.get(f"/metrics/{m.id}?date_from=2027-01-01")
    assert page.status_code == 200
    assert "Нет значений за период." in page.text and "echarts" not in page.text


def test_metric_page_rejects_bad_dates(client, db: Session):
    m = make_metric(db, "src", "boolean")
    db.commit()
    bad = client.get(f"/metrics/{m.id}?date_from=10.11.2026")
    assert bad.status_code == 400 and "ГГГГ-ММ-ДД" in bad.text
    assert client.get(f"/metrics/{m.id}?date_to=2026-13-01").status_code == 400
    reversed_ = client.get(f"/metrics/{m.id}?date_from=2026-11-02&date_to=2026-11-01")
    assert reversed_.status_code == 400 and "позже" in reversed_.text


def test_metric_page_text_metric_has_no_comparison(client, db: Session):
    m = make_metric(db, "note", "text")
    db.commit()
    page = client.get(f"/metrics/{m.id}")
    assert page.status_code == 200
    assert "Свободный текст не сравнивается" in page.text and 'name="date_from"' not in page.text


# --- ECharts tooltips: database text goes through encodeHTML ---

XSS_TITLE = "<img src=x onerror=alert(1)>"


def test_chart_tooltip_formatters_encode_database_text():
    import re
    from pathlib import Path

    folder = Path(__file__).resolve().parent.parent / "web" / "templates"
    for name in ("channel.html", "metric.html"):
        source = (folder / name).read_text(encoding="utf-8")
        assert "formatter" in source
        uses = re.findall(r".{0,40}(?:\bseriesName|\baxisValue)", source)
        assert uses, name
        for use in uses:
            assert use.endswith(
                ("encodeHTML(String(it.seriesName", "encodeHTML(String(items[0].axisValue")
            ), (
                name,
                use,
            )


def test_metric_page_chart_data_is_only_inside_tojson(client, db: Session):
    ch = named_channel(db, 1, XSS_TITLE)
    m = make_metric(db, "xss", "choice", {"options": ["<b>x</b>", "y"]}, name="Выбор")
    put(db, make_post(db, ch, 1, d(10)), m, "<b>x</b>")
    db.commit()
    page = client.get(f"/metrics/{m.id}")
    assert page.status_code == 200
    assert "<img src=x" not in page.text and "<b>x</b>" not in page.text
    assert "\\u003cimg src=x onerror=alert(1)\\u003e" in page.text  # chart axis
    assert "\\u003cb\\u003ex\\u003c/b\\u003e" in page.text  # series name
    assert "&lt;img src=x onerror=alert(1)&gt;" in page.text  # table cell


def test_channel_page_chart_data_is_only_inside_tojson(client, db: Session):
    ch = named_channel(db, 1, XSS_TITLE)
    m = make_metric(db, "xss", "choice", {"options": ["<b>x</b>", "y"]}, name="Выбор")
    put(db, make_post(db, ch, 1, d(10)), m, "<b>x</b>")
    db.commit()
    page = client.get(f"/channels/{ch.id}")
    assert page.status_code == 200
    assert "<img src=x" not in page.text and "<b>x</b>" not in page.text
    assert "\\u003cb\\u003ex\\u003c/b\\u003e" in page.text


def test_question_graph_formatter_encodes_database_text():
    """Tooltips of the question graph: texts of questions come from posts, so every use of
    `p.data.<field>` inside the formatter goes through `encodeHTML(String(...))`."""
    import re
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "web" / "templates" / "question_graph.html"
    source = path.read_text(encoding="utf-8")
    assert "formatter" in source
    tooltip = source[source.index("tooltip:") : source.index("series:")]
    uses = re.findall(r".{0,40}\bp\.data\.\w+", tooltip)
    assert uses
    for use in uses:
        assert re.search(r"encodeHTML\(String\(p\.data\.\w+$", use), use
