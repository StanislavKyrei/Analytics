import json
from datetime import UTC, date, datetime, timedelta

import pytest

from core.db.models import (
    Channel,
    Digest,
    Extraction,
    Forecast,
    MetricValue,
    Post,
    PromptSnapshot,
)
from core.metrics.store import create_metric, update_metric
from mcp_server.queries import (
    TEXT_LIMIT,
    channel_posts,
    forecast_status,
    forecasts,
    get_digest,
    get_post,
    iso_local,
    latest_digests,
    list_channels,
    list_metrics,
    metric_values,
    normalize_limit,
    parse_day,
    resolve_channel,
    search_posts,
)


def make_channel(db, tg_id, username=None, **kw) -> Channel:
    channel = Channel(
        tg_id=tg_id,
        username=username or f"mcpq{tg_id}",
        title=f"Канал {tg_id}",
        status=kw.pop("status", "active"),
        **kw,
    )
    db.add(channel)
    db.flush()
    return channel


def make_post(db, channel, n, text="текст", date=None, **kw) -> Post:
    post = Post(
        channel_id=channel.id,
        tg_msg_id=n,
        date=date or datetime(2026, 3, 1, 12, tzinfo=UTC) + timedelta(minutes=n),
        text=text,
        views=10,
        url=f"https://t.me/{channel.username}/{n}",
        status=kw.pop("status", "done"),
        **kw,
    )
    db.add(post)
    db.flush()
    return post


def add_extraction(db, post, is_current=True, summary="Итог") -> Extraction:
    if db.get(PromptSnapshot, "mcpq-snap") is None:
        db.add(PromptSnapshot(hash="mcpq-snap", text="p"))
        db.flush()
    extraction = Extraction(
        post_id=post.id,
        snapshot_hash="mcpq-snap",
        model="m",
        data={"summary": summary, "claims": []},
        quote_ok_share=1.0,
        is_current=is_current,
    )
    db.add(extraction)
    db.flush()
    return extraction


def test_normalize_limit():
    assert normalize_limit(None) == 20
    assert normalize_limit(5) == 5
    assert normalize_limit(0) == 1
    assert normalize_limit(-3) == 1
    assert normalize_limit(1000) == 100


def test_parse_day():
    assert parse_day("2026-03-05", "x") == date(2026, 3, 5)
    assert parse_day(date(2026, 3, 5), "x") == date(2026, 3, 5)
    assert parse_day(None, "x") is None
    assert parse_day("", "x") is None
    with pytest.raises(ValueError, match="date_from"):
        parse_day("05.03.2026", "date_from")


def test_iso_local_uses_app_time_zone():
    assert iso_local(datetime(2026, 3, 1, 12, 0, tzinfo=UTC)) == "2026-03-01T16:00:00+04:00"
    assert iso_local(None) is None


def test_resolve_channel(db):
    ch = make_channel(db, 9101, "MixedCase")
    assert resolve_channel(db, ch.id) is ch
    assert resolve_channel(db, str(ch.id)) is ch
    assert resolve_channel(db, "@mixedcase") is ch
    assert resolve_channel(db, "MIXEDCASE") is ch
    with pytest.raises(LookupError, match="не найден"):
        resolve_channel(db, "@nosuchchannel")
    with pytest.raises(LookupError, match="не найден"):
        resolve_channel(db, 99999999)
    with pytest.raises(ValueError):
        resolve_channel(db, "  @ ")


def test_resolve_channel_prefers_live_over_rejected(db):
    old = make_channel(db, 9102, "dupname", status="rejected")
    live = make_channel(db, 9103, "dupname")
    assert resolve_channel(db, "@dupname") is live
    assert old.id != live.id


def test_list_channels(db):
    ch = make_channel(db, 9111, role_main="analyst", side="west")
    empty = make_channel(db, 9112, status="paused")
    make_post(db, ch, 1, date=datetime(2026, 3, 1, 12, tzinfo=UTC))
    make_post(db, ch, 2, date=datetime(2026, 3, 2, 12, tzinfo=UTC))
    rows = {r["id"]: r for r in list_channels(db)}
    assert rows[ch.id]["username"] == f"@{ch.username}"
    assert rows[ch.id]["posts"] == 2
    assert rows[ch.id]["last_post"] == "2026-03-02T16:00:00+04:00"
    assert rows[ch.id]["role_main"] == "analyst"
    assert rows[ch.id]["side"] == "west"
    assert rows[empty.id]["posts"] == 0
    assert rows[empty.id]["last_post"] is None
    assert rows[empty.id]["status"] == "paused"
    json.dumps(list(rows.values()))


def test_channel_posts_order_limit_and_ref(db):
    ch = make_channel(db, 9121)
    other = make_channel(db, 9122)
    for n in range(1, 6):
        make_post(db, ch, n)
    make_post(db, other, 1, text="чужой")
    rows = channel_posts(db, f"@{ch.username}")
    assert [r["text"] for r in rows] == ["текст"] * 5
    assert [r["date"] for r in rows] == sorted((r["date"] for r in rows), reverse=True)
    assert all(r["channel_id"] == ch.id and r["channel"] == f"@{ch.username}" for r in rows)
    assert len(channel_posts(db, ch.id, limit=2)) == 2
    assert len(channel_posts(db, ch.id, limit=0)) == 1
    assert set(rows[0]) >= {"id", "date", "text", "views", "forwards", "url", "status"}
    json.dumps(rows)


def test_channel_posts_period_in_local_days(db):
    ch = make_channel(db, 9131)
    # 21:00 UTC on 3 March is 01:00 on 4 March in Tbilisi (UTC+4).
    late = make_post(db, ch, 1, date=datetime(2026, 3, 3, 21, 0, tzinfo=UTC))
    mid = make_post(db, ch, 2, date=datetime(2026, 3, 4, 10, 0, tzinfo=UTC))
    early = make_post(db, ch, 3, date=datetime(2026, 3, 1, 10, 0, tzinfo=UTC))

    def ids(**kw):
        return {r["id"] for r in channel_posts(db, ch.id, **kw)}

    assert ids(date_from="2026-03-04") == {late.id, mid.id}
    assert ids(date_to="2026-03-03") == {early.id}
    assert ids(date_from="2026-03-04", date_to="2026-03-04") == {late.id, mid.id}
    assert ids(date_from=date(2026, 3, 2), date_to=date(2026, 3, 3)) == set()
    with pytest.raises(ValueError, match="ГГГГ-ММ-ДД"):
        channel_posts(db, ch.id, date_from="вчера")
    with pytest.raises(ValueError, match="date_to"):
        channel_posts(db, ch.id, date_to="2026-13-45")


def test_channel_posts_query_and_clip(db):
    ch = make_channel(db, 9141)
    hit = make_post(db, ch, 1, text="Нефть дорожает из-за санкций " + "я" * 3000)
    make_post(db, ch, 2, text="Погода хорошая")
    rows = channel_posts(db, ch.id, query="нефть")
    assert [r["id"] for r in rows] == [hit.id]
    assert len(rows[0]["text"]) == TEXT_LIMIT + 1
    assert rows[0]["text"].endswith("…")


def test_channel_posts_unknown_channel(db):
    with pytest.raises(LookupError, match="@ghostchan"):
        channel_posts(db, "@ghostchan")


def test_get_post_with_extraction_and_metrics(db):
    ch = make_channel(db, 9151)
    post = make_post(db, ch, 1, text="Текст поста")
    add_extraction(db, post, is_current=False, summary="Старый")
    add_extraction(db, post, summary="Новый " + "я" * 3000)
    metric = create_metric(
        db, code="mcpq_tone", name="Тон", instruction="Оцени тон", type="scale",
        params={"min": 1, "max": 5},
    )  # fmt: skip
    old_version = metric.version
    db.add(MetricValue(post_id=post.id, metric_id=metric.id, metric_version=old_version, value=2))
    db.flush()
    update_metric(db, metric, instruction="Оцени тон строже")
    assert metric.version == old_version + 1
    # The value of the old version must not be shown; the current one must.
    result = get_post(db, post.id)
    assert result["metrics"] == []
    db.add(
        MetricValue(post_id=post.id, metric_id=metric.id, metric_version=metric.version, value=4)
    )
    db.flush()
    result = get_post(db, post.id)
    assert result["id"] == post.id
    assert result["text"] == "Текст поста"
    assert result["channel"] == f"@{ch.username}"
    assert result["channel_title"] == ch.title
    assert result["extraction"]["data"]["summary"].startswith("Новый")
    assert result["extraction"]["data"]["summary"].endswith("…")
    assert result["extraction"]["model"] == "m"
    assert result["extraction"]["quote_ok_share"] == 1.0
    assert result["metrics"] == [
        {
            "code": "mcpq_tone",
            "name": "Тон",
            "type": "scale",
            "version": metric.version,
            "value": 4,
        }
    ]
    json.dumps(result)


def test_get_post_without_extraction(db):
    ch = make_channel(db, 9161)
    post = make_post(db, ch, 1, status="new")
    result = get_post(db, post.id)
    assert result["extraction"] is None
    assert result["metrics"] == []
    assert result["status"] == "new"


def test_get_post_not_found(db):
    with pytest.raises(LookupError, match="не найден"):
        get_post(db, 99999999)


def test_search_posts_ru_en_and_all_channels(db):
    a = make_channel(db, 9171)
    b = make_channel(db, 9172)
    ru = make_post(db, a, 1, text="Центробанк повысил ставку")
    en = make_post(db, b, 1, text="Central bank raised the rate")
    make_post(db, b, 2, text="Совсем другое")
    assert [r["id"] for r in search_posts(db, "ставку")] == [ru.id]
    assert [r["id"] for r in search_posts(db, "raising rates")] == [en.id]
    rows = search_posts(db, "ставка OR rate")
    assert {r["id"] for r in rows} == {ru.id, en.id}
    assert {r["channel"] for r in rows} == {f"@{a.username}", f"@{b.username}"}
    json.dumps(rows)


def test_search_posts_filters(db):
    a = make_channel(db, 9181)
    b = make_channel(db, 9182)
    pa = make_post(db, a, 1, text="gold price", date=datetime(2026, 3, 1, 10, tzinfo=UTC))
    pb = make_post(db, b, 1, text="gold price", date=datetime(2026, 3, 10, 10, tzinfo=UTC))
    assert {r["id"] for r in search_posts(db, "gold")} == {pa.id, pb.id}
    assert [r["id"] for r in search_posts(db, "gold", channels=[a.id])] == [pa.id]
    assert [r["id"] for r in search_posts(db, "gold", channels=[f"@{b.username}"])] == [pb.id]
    assert [r["id"] for r in search_posts(db, "gold", date_from="2026-03-05")] == [pb.id]
    assert [r["id"] for r in search_posts(db, "gold", date_to="2026-03-05")] == [pa.id]
    assert [r["id"] for r in search_posts(db, "gold")] == [pb.id, pa.id]  # newest first
    assert len(search_posts(db, "gold", limit=1)) == 1
    with pytest.raises(LookupError):
        search_posts(db, "gold", channels=["@ghostchan"])
    with pytest.raises(ValueError, match="ГГГГ-ММ-ДД"):
        search_posts(db, "gold", date_from="bad")


def test_search_posts_empty_query(db):
    with pytest.raises(ValueError, match="Пустой"):
        search_posts(db, "   ")


def test_search_posts_limit_capped(db):
    ch = make_channel(db, 9191)
    for n in range(1, 106):
        make_post(db, ch, n, text="uniqueword")
    assert len(search_posts(db, "uniqueword")) == 20
    assert len(search_posts(db, "uniqueword", limit=500)) == 100


def make_metric(db, code, type_="scale", params=None, **kw):
    if params is None and type_ == "scale":
        params = {"min": 1, "max": 5}
    return create_metric(
        db, code=code, name=f"Метрика {code}", instruction="Оцени", type=type_, params=params, **kw
    )


def add_value(db, post, metric, value):
    db.add(
        MetricValue(
            post_id=post.id, metric_id=metric.id, metric_version=metric.version, value=value
        )
    )
    db.flush()


def test_list_metrics(db):
    metric = make_metric(db, "mcpq_list_a", group_name="Группа Я", status="active")
    make_metric(db, "mcpq_list_b", type_="text", params={})
    ch = make_channel(db, 9201)
    post = make_post(db, ch, 1)
    add_value(db, post, metric, 3)
    update_metric(db, metric, instruction="Оцени иначе")  # version 2: no values yet
    rows = {r["code"]: r for r in list_metrics(db)}
    assert rows["mcpq_list_a"]["version"] == 2
    assert rows["mcpq_list_a"]["values"] == 0
    assert rows["mcpq_list_a"]["group"] == "Группа Я"
    assert rows["mcpq_list_a"]["status"] == "active"
    assert rows["mcpq_list_a"]["params"] == {"min": 1, "max": 5}
    assert rows["mcpq_list_b"]["values"] == 0
    assert rows["mcpq_list_b"]["status"] == "draft"
    add_value(db, post, metric, 4)
    rows = {r["code"]: r for r in list_metrics(db)}
    assert rows["mcpq_list_a"]["values"] == 1
    assert set(rows["mcpq_list_a"]) >= {"name", "instruction", "type", "applies_to"}
    json.dumps(list(rows.values()))


def test_metric_values_total_and_channels(db):
    metric = make_metric(db, "mcpq_mv_scale")
    a = make_channel(db, 9211)
    b = make_channel(db, 9212)
    add_value(db, make_post(db, a, 1, date=datetime(2026, 3, 5, 10, tzinfo=UTC)), metric, 2)
    add_value(db, make_post(db, a, 2, date=datetime(2026, 4, 5, 10, tzinfo=UTC)), metric, 4)
    add_value(db, make_post(db, b, 1, date=datetime(2026, 3, 6, 10, tzinfo=UTC)), metric, 4)
    result = metric_values(db, "mcpq_mv_scale")
    assert result["metric"]["code"] == "mcpq_mv_scale"
    assert result["metric"]["type"] == "scale"
    assert result["n"] == 3
    assert result["by_month"] is False
    assert result["total"]["n"] == 3
    assert result["total"]["avg"] == pytest.approx(10 / 3)
    by_channel = {r["channel_id"]: r for r in result["channels"]}
    assert by_channel[a.id]["avg"] == 3
    assert by_channel[a.id]["channel"] == f"@{a.username}"
    assert by_channel[b.id]["n"] == 1
    assert [r["channel_id"] for r in result["channels"]] == [a.id, b.id]
    assert "samples" not in result and "months" not in result
    json.dumps(result)


def test_metric_values_filters(db):
    metric = make_metric(db, "mcpq_mv_filter")
    a = make_channel(db, 9221)
    b = make_channel(db, 9222)
    add_value(db, make_post(db, a, 1, date=datetime(2026, 3, 5, 10, tzinfo=UTC)), metric, 2)
    add_value(db, make_post(db, a, 2, date=datetime(2026, 4, 5, 10, tzinfo=UTC)), metric, 4)
    add_value(db, make_post(db, b, 1, date=datetime(2026, 4, 6, 10, tzinfo=UTC)), metric, 5)
    only_a = metric_values(db, "mcpq_mv_filter", channels=[f"@{a.username}"])
    assert only_a["total"]["avg"] == 3 and [r["channel_id"] for r in only_a["channels"]] == [a.id]
    both = metric_values(db, "mcpq_mv_filter", channels=[a.id, b.id], date_from="2026-04-01")
    assert both["total"]["avg"] == 4.5
    assert metric_values(db, "mcpq_mv_filter", date_to="2026-03-31")["total"]["avg"] == 2
    empty = metric_values(db, "mcpq_mv_filter", date_from="2027-01-01")
    assert empty["n"] == 0 and empty["total"] is None and empty["channels"] == []
    with pytest.raises(LookupError):
        metric_values(db, "mcpq_mv_filter", channels=["@ghostchan"])
    with pytest.raises(ValueError, match="ГГГГ-ММ-ДД"):
        metric_values(db, "mcpq_mv_filter", date_from="bad")


def test_metric_values_by_month_current_version_only(db):
    metric = make_metric(db, "mcpq_mv_month")
    a = make_channel(db, 9231)
    b = make_channel(db, 9232)
    old = make_post(db, a, 1, date=datetime(2026, 2, 5, 10, tzinfo=UTC))
    add_value(db, old, metric, 1)
    update_metric(db, metric, instruction="Строже")  # the old value belongs to version 1
    add_value(db, make_post(db, a, 2, date=datetime(2026, 3, 5, 10, tzinfo=UTC)), metric, 2)
    add_value(db, make_post(db, b, 1, date=datetime(2026, 3, 6, 10, tzinfo=UTC)), metric, 4)
    add_value(db, make_post(db, a, 3, date=datetime(2026, 4, 5, 10, tzinfo=UTC)), metric, 5)
    result = metric_values(db, "mcpq_mv_month", by_month=True)
    assert result["by_month"] is True
    assert result["metric"]["version"] == 2
    assert result["n"] == 3
    assert result["months"] == [
        {"month": "2026-03", "n": 2, "avg": 3},
        {"month": "2026-04", "n": 1, "avg": 5},
    ]
    assert "total" not in result and "channels" not in result
    json.dumps(result)


def test_metric_values_choice_and_text(db):
    choice = make_metric(db, "mcpq_mv_choice", type_="choice", params={"options": ["a", "b"]})
    text = make_metric(db, "mcpq_mv_text", type_="text", params={})
    ch = make_channel(db, 9241)
    for n, (c, t) in enumerate([("a", "первый"), ("a", "второй"), ("b", "т" * 3000)], start=1):
        post = make_post(db, ch, n, date=datetime(2026, 3, n, 10, tzinfo=UTC))
        add_value(db, post, choice, c)
        add_value(db, post, text, t)
    shares = metric_values(db, "mcpq_mv_choice")["total"]["shares"]
    assert shares == {"a": pytest.approx(2 / 3), "b": pytest.approx(1 / 3)}
    result = metric_values(db, "mcpq_mv_text")
    assert result["total"] is None and result["channels"] == []
    assert result["n"] == 3
    assert result["samples"][0]["value"].endswith("…")
    assert len(result["samples"][0]["value"]) == TEXT_LIMIT + 1
    assert [s["value"] for s in result["samples"][1:]] == ["второй", "первый"]  # newest first
    assert result["samples"][0]["channel"] == f"@{ch.username}"
    json.dumps(result)


def test_metric_values_unknown_metric(db):
    with pytest.raises(LookupError, match="mcpq_nope"):
        metric_values(db, "mcpq_nope")


def make_digest(db, created, titles):
    digest = Digest(
        created_at=created,
        period_from=created - timedelta(hours=12),
        period_to=created,
        content={
            "stories": [
                {"key": f"k{i}", "title": t, "what_happened": "Событие", "positions": []}
                for i, t in enumerate(titles)
            ]
        },
    )
    db.add(digest)
    db.flush()
    return digest


def test_latest_digests_titles_order_and_limit(db):
    base = datetime(2099, 1, 1, 12, tzinfo=UTC)
    digests = [make_digest(db, base + timedelta(hours=i), [f"Сюжет {i}"]) for i in range(7)]
    digests[-1].content = {"stories": [{"key": "x", "title": "Длинный " + "я" * 3000}]}
    db.flush()
    rows = latest_digests(db)
    assert [r["id"] for r in rows] == [d.id for d in reversed(digests)][:5]
    assert rows[1]["titles"] == ["Сюжет 5"]
    assert rows[0]["titles"][0].endswith("…")
    assert rows[1]["created_at"] == "2099-01-01T21:00:00+04:00"
    assert rows[1]["period_from"] == "2099-01-01T09:00:00+04:00"
    assert "stories" not in rows[0] and "content" not in rows[0]
    assert len(latest_digests(db, 2)) == 2
    assert len(latest_digests(db, 0)) == 1
    assert len(latest_digests(db, 1000)) <= 100
    json.dumps(rows)


def test_latest_digests_empty_stories(db):
    digest = make_digest(db, datetime(2099, 2, 1, 12, tzinfo=UTC), [])
    assert latest_digests(db, 1) == [
        {
            "id": digest.id,
            "created_at": "2099-02-01T16:00:00+04:00",
            "period_from": "2099-02-01T04:00:00+04:00",
            "period_to": "2099-02-01T16:00:00+04:00",
            "titles": [],
        }
    ]


def test_get_digest(db):
    digest = make_digest(db, datetime(2026, 3, 1, 12, tzinfo=UTC), ["Нефть", "Газ"])
    digest.content = {
        "stories": [
            {
                "title": "Нефть",
                "what_happened": "я" * 3000,
                "positions": [{"channel_id": 1, "post_ids": [5], "text": "т"}],
            },
            {"title": "Газ"},
        ]
    }
    db.flush()
    result = get_digest(db, digest.id)
    assert result["id"] == digest.id
    assert result["created_at"] == "2026-03-01T16:00:00+04:00"
    assert [s["title"] for s in result["stories"]] == ["Нефть", "Газ"]
    assert result["stories"][0]["what_happened"].endswith("…")
    assert result["stories"][0]["positions"][0]["post_ids"] == [5]
    json.dumps(result)


def test_get_digest_not_found(db):
    with pytest.raises(LookupError, match="не найдена"):
        get_digest(db, 99999999)


NOW = datetime(2026, 6, 15, 12, tzinfo=UTC)  # 15 June in Tbilisi


def add_forecast(db, post, extraction, local_id, deadline=None, outcome=None, **kw) -> Forecast:
    forecast = Forecast(
        post_id=post.id,
        extraction_id=extraction.id,
        claim_local_id=local_id,
        text=kw.pop("text", f"Прогноз {local_id}"),
        deadline=deadline,
        outcome=outcome,
        resolved_at=NOW if outcome else None,
        **kw,
    )
    db.add(forecast)
    db.flush()
    return forecast


def test_forecast_status():
    today = date(2026, 6, 15)
    assert forecast_status(None, date(2026, 6, 15), today) == "open"
    assert forecast_status(None, date(2026, 12, 1), today) == "open"
    assert forecast_status(None, date(2026, 6, 14), today) == "due"
    assert forecast_status(None, None, today) == "unverifiable"
    for outcome in ("yes", "no", "void"):
        assert forecast_status(outcome, date(2026, 6, 14), today) == "resolved"
        assert forecast_status(outcome, None, today) == "resolved"


def test_forecasts_by_status(db):
    ch = make_channel(db, 9301)
    post = make_post(db, ch, 1)
    ext = add_extraction(db, post)
    f_open = add_forecast(db, post, ext, "c1", date(2026, 6, 15), probability=0.7)
    f_due = add_forecast(db, post, ext, "c2", date(2026, 6, 14), criterion="Критерий")
    f_due_old = add_forecast(db, post, ext, "c3", date(2026, 1, 1))
    f_unv = add_forecast(db, post, ext, "c4")
    f_res = add_forecast(db, post, ext, "c5", date(2026, 5, 1), outcome="yes")
    f_void = add_forecast(db, post, ext, "c6", None, outcome="void")

    def ids(status):
        return [r["id"] for r in forecasts(db, ch.id, status, now=NOW)]

    assert ids("open") == [f_open.id]
    assert ids("due") == [f_due_old.id, f_due.id]  # oldest deadline first
    assert ids("unverifiable") == [f_unv.id]
    assert set(ids("resolved")) == {f_res.id, f_void.id}
    assert len(ids(None)) == 6
    assert ids("DUE ") == ids("due")
    rows = {r["id"]: r for r in forecasts(db, ch.id, now=NOW)}
    assert {i: r["status"] for i, r in rows.items()} == {
        f_open.id: "open",
        f_due.id: "due",
        f_due_old.id: "due",
        f_unv.id: "unverifiable",
        f_res.id: "resolved",
        f_void.id: "resolved",
    }
    row = rows[f_due.id]
    assert row["criterion"] == "Критерий"
    assert row["deadline"] == "2026-06-14"
    assert row["post_id"] == post.id
    assert row["post_url"] == post.url
    assert row["channel"] == f"@{ch.username}"
    assert rows[f_open.id]["probability"] == 0.7
    assert rows[f_res.id]["outcome"] == "yes"
    assert rows[f_res.id]["resolved_at"] == "2026-06-15T16:00:00+04:00"
    json.dumps(list(rows.values()))


def test_forecasts_deadline_uses_local_day(db):
    ch = make_channel(db, 9311)
    post = make_post(db, ch, 1)
    forecast = add_forecast(db, post, add_extraction(db, post), "c1", date(2026, 6, 15))
    # 21:00 UTC on 15 June is already 16 June in Tbilisi: the deadline of the 15th has passed.
    late = datetime(2026, 6, 15, 21, 0, tzinfo=UTC)
    assert [r["id"] for r in forecasts(db, ch.id, "due", now=late)] == [forecast.id]
    assert forecasts(db, ch.id, "open", now=late) == []
    assert [r["id"] for r in forecasts(db, ch.id, "open", now=NOW)] == [forecast.id]


def test_forecasts_only_current_extractions(db):
    ch = make_channel(db, 9321)
    post = make_post(db, ch, 1)
    old = add_extraction(db, post, is_current=False)
    new = add_extraction(db, post)
    add_forecast(db, post, old, "c1", date(2026, 1, 1), text="Старый")
    current = add_forecast(db, post, new, "c1", date(2026, 1, 1), text="Новый")
    rows = forecasts(db, ch.id, now=NOW)
    assert [r["id"] for r in rows] == [current.id]
    assert rows[0]["text"] == "Новый"
    assert rows[0]["from_previous"] is False


def test_forecasts_with_outcome_from_replaced_extraction_are_visible(db):
    ch = make_channel(db, 9322)
    post = make_post(db, ch, 1)
    old = add_extraction(db, post, is_current=False)
    new = add_extraction(db, post)
    resolved = add_forecast(db, post, old, "c1", date(2026, 1, 1), outcome="yes", text="Исход")
    add_forecast(db, post, old, "c2", date(2026, 1, 1), text="Без исхода")
    current = add_forecast(db, post, new, "c1", date(2026, 1, 1), text="Новый")

    rows = {r["id"]: r for r in forecasts(db, ch.id, now=NOW)}
    assert set(rows) == {resolved.id, current.id}
    assert rows[resolved.id]["from_previous"] is True
    assert rows[current.id]["from_previous"] is False
    assert [r["id"] for r in forecasts(db, ch.id, "resolved", now=NOW)] == [resolved.id]
    assert [r["id"] for r in forecasts(db, ch.id, "due", now=NOW)] == [current.id]


def test_forecasts_channel_filter_and_limit(db):
    a = make_channel(db, 9331)
    b = make_channel(db, 9332)
    pa, pb = make_post(db, a, 1), make_post(db, b, 1)
    fa = add_forecast(db, pa, add_extraction(db, pa), "c1", date(2026, 1, 1))
    fb = add_forecast(db, pb, add_extraction(db, pb), "c1", date(2026, 1, 1))
    assert [r["id"] for r in forecasts(db, a.id, "due", now=NOW)] == [fa.id]
    assert [r["id"] for r in forecasts(db, f"@{b.username}", "due", now=NOW)] == [fb.id]
    all_due = {r["id"] for r in forecasts(db, None, "due", now=NOW, limit=100)}
    assert {fa.id, fb.id} <= all_due
    assert len(forecasts(db, a.id, limit=0, now=NOW)) == 1
    with pytest.raises(LookupError, match="ghostchan"):
        forecasts(db, "@ghostchan")


def test_forecasts_bad_status_and_clip(db):
    with pytest.raises(ValueError, match="open"):
        forecasts(db, status="maybe")
    ch = make_channel(db, 9341)
    post = make_post(db, ch, 1)
    add_forecast(db, post, add_extraction(db, post), "c1", None, text="я" * 3000)
    rows = forecasts(db, ch.id)
    assert len(rows[0]["text"]) == TEXT_LIMIT + 1
    assert rows[0]["status"] == "unverifiable"
