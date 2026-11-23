import subprocess
import sys
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from core.collector.subscriptions import (
    SUB_ERR_INVITE,
    SUB_ERR_PRIVATE,
    read_invite,
    save_invite,
)
from core.config import Settings
from core.db.models import (
    Channel,
    ChannelInvite,
    ChannelView,
    Extraction,
    Forecast,
    LlmUsage,
    Post,
    Prompt,
    PromptSnapshot,
)
from core.db.settings import get_setting, set_setting
from core.llm_gateway import (
    BudgetExceeded,
    LLMBadResponse,
    LLMError,
    LLMRejected,
    LLMResult,
    PeakHoursDeferred,
)
from core.profile.view import VIEW_ATTEMPTS_KEY
from tests.test_forecasts import calibrated_channel
from tests.test_llm_registry import seed_model_id
from tests.test_profile_positions import NOW as POS_NOW
from tests.test_profile_positions import _channel as pos_channel
from tests.test_profile_positions import _claim as pos_claim
from tests.test_profile_positions import _digest as pos_digest
from tests.test_profile_positions import _entry as pos_entry
from tests.test_profile_positions import _link as pos_link
from tests.test_profile_positions import _post as pos_post
from tests.test_profile_positions import _story as pos_story
from tests.test_profile_positions import _thesis as pos_thesis
from tests.test_profile_trust import _claim as trust_claim
from tests.test_profile_trust import _extraction as trust_extraction
from web.app import app
from web.deps import get_app_settings, get_llm, get_session
from web.routes.channels import (
    CHANNEL_PURPOSE_MAX,
    channel_costs,
    history_loaded,
    progress_percent,
)
from web.templating import (
    budget_banner,
    clip,
    local_dt,
    status_label,
    subscription_label,
    usd,
)

SETTINGS = Settings(
    database_url="postgresql://x/x", tg_api_id=1, tg_api_hash="h", tg_session_path="/nonexistent/s"
)


@pytest.fixture
def client(db: Session, monkeypatch) -> Iterator[TestClient]:
    # The budget banner opens its own session: point it at the test database too.
    monkeypatch.setattr("web.templating.session_factory", lambda: nullcontext(db))
    app.dependency_overrides[get_session] = lambda: db
    app.dependency_overrides[get_app_settings] = lambda: SETTINGS
    yield TestClient(app, follow_redirects=False)
    app.dependency_overrides.clear()


def make_channel(db: Session, tg_id=1, **kw) -> Channel:
    values = (
        dict(tg_id=tg_id, username=f"chan{tg_id}", title=f"Канал {tg_id}", status="active") | kw
    )
    channel = Channel(**values)
    db.add(channel)
    db.commit()
    return channel


def make_post(db: Session, channel: Channel, n: int, text="text", date=None, **kw) -> Post:
    post = Post(
        channel_id=channel.id,
        tg_msg_id=n,
        date=date or datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=n),
        text=text,
        views=kw.pop("views", 100),
        url=f"https://t.me/{channel.username}/{n}",
        **kw,
    )
    db.add(post)
    db.commit()
    return post


# --- helpers ---


def test_progress_percent():
    def ch(**kw):
        return Channel(status=kw.pop("status", "backfill"), **kw)

    assert progress_percent(ch(backfill_done=50, backfill_total=200)) == 25
    assert progress_percent(ch(backfill_done=500, backfill_total=200)) == 100  # capped
    assert progress_percent(ch(backfill_done=5, backfill_total=None)) is None
    assert progress_percent(ch(backfill_done=5, backfill_total=0)) is None
    assert progress_percent(ch(status="active", backfill_done=0, backfill_total=None)) == 100
    paused_unfinished = ch(status="paused", backfill_done=10, backfill_total=100)
    assert progress_percent(paused_unfinished) == 10
    paused_done = ch(status="paused", last_polled_at=datetime(2026, 1, 1, tzinfo=UTC))
    assert progress_percent(paused_done) == 100


def test_history_loaded():
    def ch(**kw):
        return Channel(status=kw.pop("status", "backfill"), **kw)

    assert history_loaded(ch(backfill_done=1200, backfill_total=5000)) == "1200 из ~5000"
    assert history_loaded(ch(backfill_done=700, backfill_total=None)) == "700"
    assert history_loaded(ch(status="paused", backfill_done=10, backfill_total=100)) == "10 из ~100"
    assert history_loaded(ch(status="active", backfill_done=5000, backfill_total=5000)) is None
    assert history_loaded(ch(status="new", backfill_done=0)) is None
    paused_done = ch(status="paused", last_polled_at=datetime(2026, 1, 1, tzinfo=UTC))
    assert history_loaded(paused_done) is None


def test_local_dt_is_tbilisi_and_clip():
    assert local_dt(datetime(2026, 1, 1, 21, 30, tzinfo=UTC)) == "02.01.2026 01:30"
    assert local_dt(None) == "—"
    assert clip("abc", 5) == "abc"
    assert clip("a" * 10, 5) == "aaaaa…"


def test_usd_and_status_label():
    assert usd(None) == "—"
    assert usd(0.0005) == "$0.0005"
    assert usd(12.345) == "$12.35"
    assert status_label("new") == "ожидает воркера"
    assert status_label("unknown") == "unknown"


# --- budget banner ---


def add_usage(db: Session, cost: float) -> None:
    db.add(
        LlmUsage(
            ts=datetime.now(UTC), purpose="extraction", priority="daily", model="m", cost_usd=cost
        )
    )
    db.commit()


def test_banner_hidden_below_limit(client, db):
    set_setting(db, "monthly_limit_usd", 10)
    add_usage(db, 9.99)
    assert "Лимит исчерпан" not in client.get("/channels").text
    assert "Лимит исчерпан" not in client.get("/digests").text


def test_banner_visible_at_limit(client, db):
    set_setting(db, "monthly_limit_usd", 10)
    add_usage(db, 10)
    for path in ("/channels", "/digests", "/"):
        text = client.get(path).text
        assert "Лимит исчерпан" in text
        assert "$10.00 из $10.00" in text


def test_banner_follows_limit_setting(client, db):
    add_usage(db, 10)
    set_setting(db, "monthly_limit_usd", 20)
    assert budget_banner() is None
    set_setting(db, "monthly_limit_usd", 5)
    assert "Лимит исчерпан" in budget_banner()


def test_banner_database_error_does_not_break_page(client, monkeypatch, caplog):
    def broken():
        raise RuntimeError("db is down")

    monkeypatch.setattr("web.templating.session_factory", broken)
    assert budget_banner() is None
    response = client.get("/digests")
    assert response.status_code == 200
    assert "Лимит исчерпан" not in response.text
    assert "Cannot check the monthly LLM limit" in caplog.text


# --- list ---


def test_list_shows_channels_counts_progress_and_local_time(client, db):
    a = make_channel(
        db,
        1,
        status="backfill",
        role_main="Аналитик",
        backfill_done=50,
        backfill_total=200,
        last_polled_at=datetime(2026, 1, 1, 21, 30, tzinfo=UTC),
    )
    b = make_channel(db, 2)
    for n in range(1, 4):
        make_post(db, a, n)
    make_post(db, b, 1)

    html = client.get("/channels").text

    assert "Канал 1" in html and "@chan1" in html and "Аналитик" in html
    assert "загрузка истории" in html
    assert "25%" in html and "100%" in html
    assert "02.01.2026 01:30" in html  # 21:30 UTC is 01:30 next day in Tbilisi
    rows = {
        row.split("</a>")[0].split(">")[-1]: row for row in html.split("<tr>")[1:] if "<a " in row
    }
    assert '<td class="num">3</td>' in rows["Канал 1"]
    assert '<td class="num">1</td>' in rows["Канал 2"]


def test_channel_costs_month_and_total_per_channel(db):
    now = datetime(2026, 5, 15, 12, tzinfo=UTC)
    a, b, c = make_channel(db, 1), make_channel(db, 2), make_channel(db, 3)
    add_extraction(
        db, make_post(db, a, 1), cost_usd=0.5, created_at=datetime(2026, 4, 30, 23, tzinfo=UTC)
    )
    add_extraction(
        db, make_post(db, a, 2), cost_usd=0.25, created_at=datetime(2026, 5, 1, tzinfo=UTC)
    )
    add_extraction(
        db, make_post(db, a, 3), cost_usd=0.125, created_at=datetime(2026, 5, 10, tzinfo=UTC)
    )
    add_extraction(
        db, make_post(db, b, 1), cost_usd=2.0, created_at=datetime(2026, 3, 1, tzinfo=UTC)
    )
    add_extraction(
        db, make_post(db, b, 2), cost_usd=1.0, created_at=datetime(2026, 5, 2, tzinfo=UTC)
    )
    make_post(db, c, 1)

    costs = channel_costs(db, now)

    assert costs[a.id] == (0.375, 0.875)
    assert costs[b.id] == (1.0, 3.0)
    assert c.id not in costs


def test_channel_costs_month_is_zero_when_only_old_extractions(db):
    ch = make_channel(db, 1)
    old = datetime(2026, 1, 5, tzinfo=UTC)
    add_extraction(db, make_post(db, ch, 1), cost_usd=0.4, created_at=old)

    assert channel_costs(db, datetime(2026, 5, 15, tzinfo=UTC)) == {ch.id: (0.0, 0.4)}


def test_list_shows_cost_month_with_total_in_hint(client, db):
    now = datetime.now(UTC)
    a, b = make_channel(db, 1), make_channel(db, 2)
    make_channel(db, 3)  # no extractions
    long_ago = now - timedelta(days=100)
    add_extraction(db, make_post(db, a, 1), cost_usd=0.25, created_at=long_ago)
    add_extraction(db, make_post(db, a, 2), cost_usd=0.5, created_at=now)
    add_extraction(db, make_post(db, b, 1), cost_usd=3.0, created_at=long_ago)
    add_extraction(db, make_post(db, b, 2), cost_usd=0.001, created_at=now)

    html = client.get("/channels").text

    rows = {
        row.split("</a>")[0].split(">")[-1]: row for row in html.split("<tr>")[1:] if "<a " in row
    }
    assert '<th class="num">Расход</th>' in html
    assert '<td class="num" title="Всего: $0.7500">$0.5000</td>' in rows["Канал 1"]
    assert '<td class="num" title="Всего: $3.00">$0.0010</td>' in rows["Канал 2"]
    assert '<td class="num" title="Всего: $0.0000">$0.0000</td>' in rows["Канал 3"]


def test_list_costs_use_one_query_for_all_channels(client, db):
    from sqlalchemy import event

    for n in range(1, 5):
        add_extraction(db, make_post(db, make_channel(db, n), 1), cost_usd=0.1)
    statements: list[str] = []

    def record(conn, cursor, statement, *args):
        statements.append(statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", record)
    try:
        assert client.get("/channels").status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert sum("sum(extractions.cost_usd)" in s for s in statements) == 1


def test_list_empty_and_role_options(client):
    html = client.get("/channels").text

    assert "Каналов пока нет" in html
    assert "Аналитик" in html  # from the roles setting
    assert '<option value="12" selected>' in html


def test_menu_item_is_active_on_channel_pages(client, db):
    ch = make_channel(db)
    assert 'class="active"' in client.get(f"/channels/{ch.id}").text


# --- tabs: work / archive / rejected ---


def listed(html: str) -> set[str]:
    """Titles of the channels in the list table."""
    return {row.split("</a>")[0].split(">")[-1] for row in html.split("<tr>")[1:] if "<a " in row}


def tab_link(html: str, href: str) -> str:
    """The `<a>` of the tab with this href."""
    return html.split(f'<a href="{href}" class="tab')[1].split("</a>")[0]


@pytest.fixture
def tab_channels(db):
    statuses = ("new", "review", "backfill", "active", "paused", "archived", "archived", "rejected")
    return [make_channel(db, n, status=s) for n, s in enumerate(statuses, start=1)]


@pytest.mark.parametrize(
    ("tab", "titles"),
    [
        (None, {"Канал 1", "Канал 2", "Канал 3", "Канал 4", "Канал 5"}),
        ("work", {"Канал 1", "Канал 2", "Канал 3", "Канал 4", "Канал 5"}),
        ("archive", {"Канал 6", "Канал 7"}),
        ("rejected", {"Канал 8"}),
    ],
)
def test_tabs_show_channels_by_status(client, tab_channels, tab, titles):
    params = {"tab": tab} if tab else {}
    html = client.get("/channels", params=params).text

    assert listed(html) == titles
    assert 'aria-current="page"' in tab_link(
        html, "/channels" if tab in (None, "work") else f"/channels?tab={tab}"
    )


def test_tabs_show_counts_from_one_group_by(client, db, tab_channels):
    from sqlalchemy import event

    statements: list[str] = []

    def record(conn, cursor, statement, *args):
        statements.append(statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", record)
    try:
        html = client.get("/channels?tab=archive").text
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert "В работе" in tab_link(html, "/channels") and ">5</span>" in tab_link(html, "/channels")
    assert ">2</span>" in tab_link(html, "/channels?tab=archive")
    assert ">1</span>" in tab_link(html, "/channels?tab=rejected")
    assert sum("GROUP BY channels.status" in s for s in statements) == 1


def test_stats_only_on_work_tab(client, db):
    make_channel(db, 1, status="active")
    make_channel(db, 2, status="archived")

    work = client.get("/channels").text
    archive = client.get("/channels?tab=archive").text

    assert "Всего каналов" in work and "Активных" in work
    assert "Всего каналов" not in archive


@pytest.mark.parametrize(
    ("tab", "text"),
    [("archive", "В архиве каналов нет"), ("rejected", "Отклонённых каналов нет")],
)
def test_empty_tab_shows_empty_state(client, db, tab, text):
    make_channel(db, 1, status="active")

    html = client.get("/channels", params={"tab": tab}).text

    assert '<div class="empty">' in html and text in html
    assert listed(html) == set()
    assert '<details class="dropdown">' in html  # the add form stays closed


@pytest.mark.parametrize("tab", ["x", "archived", ""])
def test_unknown_tab_is_422(client, tab):
    assert client.get("/channels", params={"tab": tab}).status_code == 422


def test_nav_badge_counts_review_not_archived(db, monkeypatch):
    from web.templating import nav_counts

    monkeypatch.setattr("web.templating.session_factory", lambda: nullcontext(db))
    make_channel(db, 1, status="review")
    make_channel(db, 2, status="archived")
    make_channel(db, 3, status="archived", analyze_only=True)

    assert nav_counts()["/channels"] == 1


# --- status transitions: pause / resume / archive / unarchive ---


def test_pause_and_resume_restore_backfill_or_active(client, db):
    unfinished = make_channel(db, 1, status="backfill")
    finished = make_channel(db, 2, status="active", last_polled_at=datetime.now(UTC))

    for ch in (unfinished, finished):
        response = client.post(f"/channels/{ch.id}/pause")
        assert response.status_code == 303 and response.headers["location"] == "/channels"
        db.refresh(ch)
        assert ch.status == "paused"

    client.post(f"/channels/{unfinished.id}/resume")
    client.post(f"/channels/{finished.id}/resume", data={"next": f"/channels/{finished.id}"})
    db.refresh(unfinished)
    db.refresh(finished)
    assert unfinished.status == "backfill"
    assert finished.status == "active"


HTMX = {"HX-Request": "true"}
ARCHIVE_CONFIRM = "Канал перестанет собираться и анализироваться. Данные сохранятся"
# (action, status before, status after); unarchive of a quick-analysis channel is tested apart.
TRANSITIONS = [
    ("pause", "active", "paused"),
    ("pause", "backfill", "paused"),
    ("resume", "paused", "backfill"),
    ("archive", "review", "archived"),
    ("archive", "backfill", "archived"),
    ("archive", "active", "archived"),
    ("archive", "paused", "archived"),
    ("unarchive", "archived", "paused"),
]
VALID_FROM = {"pause": "active", "resume": "paused", "archive": "active", "unarchive": "archived"}
INVALID = [
    ("pause", "paused"),
    ("pause", "rejected"),
    ("resume", "active"),
    ("archive", "new"),
    ("archive", "archived"),
    ("archive", "rejected"),
    ("unarchive", "paused"),
]


@pytest.mark.parametrize(("action", "before", "after"), TRANSITIONS)
def test_transition_htmx_returns_the_row(client, db, action, before, after):
    ch = make_channel(db, 1, status=before)
    make_post(db, ch, 1)

    response = client.post(f"/channels/{ch.id}/{action}", headers=HTMX)

    assert response.status_code == 200
    html = response.text
    assert html.lstrip().startswith("<tr") and "<html" not in html
    assert "Канал 1" in html and '<td class="num">1</td>' in html
    assert status_label(after) in html
    db.refresh(ch)
    assert ch.status == after


@pytest.mark.parametrize(("action", "before", "after"), TRANSITIONS)
def test_transition_form_redirects_to_next(client, db, action, before, after):
    ch = make_channel(db, 1, status=before)

    response = client.post(f"/channels/{ch.id}/{action}", data={"next": f"/channels/{ch.id}"})

    assert response.status_code == 303
    assert response.headers["location"] == f"/channels/{ch.id}"
    db.refresh(ch)
    assert ch.status == after


@pytest.mark.parametrize("action", list(VALID_FROM))
def test_transition_unsafe_next_goes_to_list(client, db, action):
    ch = make_channel(db, 1, status=VALID_FROM[action])

    response = client.post(f"/channels/{ch.id}/{action}", data={"next": "https://evil.example"})

    assert response.status_code == 303 and response.headers["location"] == "/channels"


def test_unarchive_quick_analysis_channel_returns_to_review(client, db):
    ch = make_channel(db, 1, status="archived", analyze_only=True)

    response = client.post(f"/channels/{ch.id}/unarchive", headers=HTMX)

    assert response.status_code == 200
    db.refresh(ch)
    assert ch.status == "review"


@pytest.mark.parametrize(("action", "before"), INVALID)
def test_invalid_transition_htmx_is_400_row_and_status_kept(client, db, action, before):
    ch = make_channel(db, 1, status=before)  # committed: the route's rollback keeps it

    response = client.post(f"/channels/{ch.id}/{action}", headers=HTMX)

    assert response.status_code == 400
    assert response.text.lstrip().startswith("<tr")
    assert '<p class="status fail">' in response.text
    db.refresh(ch)
    assert ch.status == before


@pytest.mark.parametrize(("action", "before"), INVALID)
def test_invalid_transition_form_is_400_list_and_status_kept(client, db, action, before):
    ch = make_channel(db, 1, status=before)

    response = client.post(f"/channels/{ch.id}/{action}", data={"next": f"/channels/{ch.id}"})

    assert response.status_code == 400
    assert "<h1" in response.text and '<p class="status fail">' in response.text
    db.refresh(ch)
    assert ch.status == before


@pytest.mark.parametrize("action", list(VALID_FROM))
def test_transition_unknown_channel_is_404(client, action):
    assert client.post(f"/channels/9999/{action}").status_code == 404
    assert client.post(f"/channels/9999/{action}", headers=HTMX).status_code == 404


def row_buttons(html: str) -> set[str]:
    names = {"Пауза", "Возобновить", "В архив", "Из архива"}
    return {name for name in names if f">{name}</button>" in html}


@pytest.mark.parametrize(
    ("status", "buttons"),
    [
        ("new", set()),
        ("review", {"В архив"}),
        ("backfill", {"Пауза", "В архив"}),
        ("active", {"Пауза", "В архив"}),
        ("paused", {"Возобновить", "В архив"}),
        ("archived", {"Из архива"}),
        ("rejected", set()),
    ],
)
def test_buttons_follow_status(client, db, status, buttons):
    make_channel(db, 1, status=status)
    tab = {"archived": "archive", "rejected": "rejected"}.get(status, "work")
    assert row_buttons(client.get("/channels", params={"tab": tab}).text) == buttons


def test_row_buttons_swap_the_row_and_archive_asks_to_confirm(client, db):
    ch = make_channel(db, 1, status="active")

    html = client.get("/channels").text

    assert f'hx-post="/channels/{ch.id}/pause" hx-target="closest tr" hx-swap="outerHTML"' in html
    assert f'hx-post="/channels/{ch.id}/archive"' in html
    assert f'hx-confirm="{ARCHIVE_CONFIRM}"' in html
    assert html.count("hx-confirm=") == 1  # only "В архив"
    assert 'name="next"' not in html  # the row form falls back to the list


def test_htmx_row_has_the_next_buttons(client, db):
    ch = make_channel(db, 1, status="active")

    html = client.post(f"/channels/{ch.id}/archive", headers=HTMX).text

    assert row_buttons(html) == {"Из архива"}
    assert f'hx-post="/channels/{ch.id}/unarchive"' in html


def test_card_actions_partial_is_a_plain_form_back_to_the_card(db):
    from web.templating import templates

    ch = make_channel(db, 1, status="paused")
    html = templates.get_template("_channel_actions.html").render(ch=ch, htmx=False)

    assert "hx-post" not in html and "hx-target" not in html
    assert html.count(f'<input type="hidden" name="next" value="/channels/{ch.id}">') == 2
    assert f'action="/channels/{ch.id}/resume"' in html
    assert f'hx-confirm="{ARCHIVE_CONFIRM}"' in html


@pytest.mark.parametrize(
    ("status", "buttons"),
    [
        ("new", set()),
        ("backfill", {"Пауза", "В архив"}),
        ("active", {"Пауза", "В архив"}),
        ("paused", {"Возобновить", "В архив"}),
        ("archived", {"Из архива"}),
        ("rejected", set()),
    ],
)
def test_card_buttons_follow_status(client, db, status, buttons):
    ch = make_channel(db, 1, status=status)

    html = client.get(f"/channels/{ch.id}").text

    assert row_buttons(html) == buttons
    assert 'hx-target="closest tr"' not in html
    assert html.count(f'name="next" value="/channels/{ch.id}"') == len(buttons)


def test_card_archive_asks_to_confirm_without_htmx(client, db):
    ch = make_channel(db, 1, status="active")

    html = client.get(f"/channels/{ch.id}").text

    assert f'action="/channels/{ch.id}/archive"' in html
    assert f'hx-confirm="{ARCHIVE_CONFIRM}"' in html
    # htmx skips hx-confirm on a form without hx-post: the browser asks via onsubmit
    assert html.count("onsubmit=\"return confirm(this.getAttribute('hx-confirm'))\"") == 1


def test_archived_channel_page_and_feed_open(client, db):
    ch = make_channel(db, 1, status="archived")
    make_post(db, ch, 1, "Архивный пост")

    page = client.get(f"/channels/{ch.id}")
    feed = client.get(f"/channels/{ch.id}/posts")

    assert page.status_code == 200 and "Архивный пост" in page.text
    assert status_label("archived") in page.text
    assert feed.status_code == 200 and "Архивный пост" in feed.text


@pytest.mark.parametrize("action", list(VALID_FROM))
def test_transition_with_foreign_origin_is_rejected(client, db, action):
    ch = make_channel(db, 1, status=VALID_FROM[action])

    response = client.post(
        f"/channels/{ch.id}/{action}", headers=HTMX | {"Origin": "http://evil.example"}
    )

    assert response.status_code == 403
    db.refresh(ch)
    assert ch.status == VALID_FROM[action]


# --- add form ---


def test_add_channel_queues_new_row_without_telegram(client, db):
    response = client.post(
        "/channels",
        data={"username": "@Chan", "months": "6", "role": "Аналитик", "purpose": " следить "},
    )

    assert response.status_code == 303 and response.headers["location"] == "/channels"
    ch = db.scalar(select(Channel))
    assert (ch.tg_id, ch.username, ch.status, ch.backfill_months) == (None, "chan", "new", 6)
    assert (ch.role_main, ch.purpose) == ("Аналитик", "следить")


def test_new_channel_is_listed_by_username_and_waits_for_worker(client, db):
    client.post("/channels", data={"username": "https://t.me/Some_Chan", "months": "12"})

    html = client.get("/channels").text

    assert "@some_chan" in html
    assert "ожидает воркера" in html
    assert "(без названия)" not in html
    assert client.get(f"/channels/{db.scalar(select(Channel.id))}").status_code == 200


def test_add_channel_already_exists(client, db):
    form = {"username": "@Chan", "months": "12"}
    client.post("/channels", data=form)

    response = client.post("/channels", data={"username": "chan", "months": "3"})

    assert response.status_code == 200
    assert "Канал @chan уже добавлен (статус: ожидает воркера)" in response.text
    assert len(db.scalars(select(Channel)).all()) == 1


def test_add_archived_channel_again_links_to_it(client, db):
    ch = make_channel(db, 1, username="chan", status="archived")

    response = client.post("/channels", data={"username": "@Chan", "months": "3"})

    assert response.status_code == 200
    assert f'<a href="/channels/{ch.id}">Канал @chan в архиве</a>' in response.text
    assert "уже добавлен" not in response.text
    assert 'aria-current="page"' in tab_link(response.text, "/channels?tab=archive")
    assert listed(response.text) == {"Канал 1"}
    assert db.scalars(select(Channel.status)).all() == ["archived"]


def test_add_channel_again_after_rejection_creates_new_row(client, db):
    make_channel(db, None, username="chan", status="rejected", error="Канал не найден")

    response = client.post("/channels", data={"username": "@chan", "months": "12"})

    assert response.status_code == 303
    assert sorted(db.scalars(select(Channel.status)).all()) == ["new", "rejected"]


def test_rejected_channel_shows_error(client, db):
    make_channel(db, 1, status="rejected", error="Канал не найден в Telegram")

    html = client.get("/channels?tab=rejected").text

    assert "отклонён" in html and "Канал не найден в Telegram" in html


@pytest.mark.parametrize(
    ("data", "text"),
    [
        ({"username": "  @ ", "months": "12"}, "Не удалось разобрать канал"),
        ({"username": "bad-name", "months": "12"}, "Не удалось разобрать канал"),
        ({"username": "@Chan", "months": "2"}, "Период должен быть"),
        ({"username": "@Chan", "months": "12", "role": "Нет такой роли"}, "Такой роли нет"),
    ],
)
def test_add_channel_validation(client, db, data, text):
    response = client.post("/channels", data=data)

    assert response.status_code == 400
    assert 'class="status fail"' in response.text and text in response.text
    assert db.scalar(select(Channel)) is None


def test_add_channel_purpose_length_limit(client, db):
    ok = client.post(
        "/channels",
        data={"username": "@Chan", "months": "12", "purpose": "я" * CHANNEL_PURPOSE_MAX},
    )
    assert ok.status_code == 303
    assert len(db.scalar(select(Channel.purpose))) == CHANNEL_PURPOSE_MAX

    response = client.post(
        "/channels",
        data={"username": "@Other", "months": "12", "purpose": "я" * (CHANNEL_PURPOSE_MAX + 1)},
    )

    assert response.status_code == 400
    assert "Цель не длиннее" in response.text
    assert db.scalars(select(Channel.username)).all() == ["chan"]


INVITE = "AbCdEf_12-xyZ9"
INVITE_ADDED = "Канал по ссылке добавлен, воркер подпишется и прочитает его"


@pytest.mark.parametrize("text", ["@Chan", "t.me/chan", "https://t.me/Chan/123"])
def test_add_channel_by_username_forms(client, db, text):
    response = client.post("/channels", data={"username": text, "months": "6"})

    assert response.status_code == 303 and response.headers["location"] == "/channels"
    ch = db.scalar(select(Channel))
    assert (ch.username, ch.status, ch.backfill_months) == ("chan", "new", 6)
    assert db.scalar(select(ChannelInvite)) is None


@pytest.mark.parametrize("text", [f"t.me/+{INVITE}", f"https://t.me/joinchat/{INVITE}"])
def test_add_channel_by_invite_link(client, db, text):
    response = client.post(
        "/channels", data={"username": text, "months": "3", "role": "Аналитик", "purpose": "x"}
    )

    assert response.status_code == 200 and INVITE_ADDED in response.text
    assert INVITE not in response.text
    ch = db.scalar(select(Channel))
    assert (ch.username, ch.status, ch.subscription, ch.backfill_months) == (
        None,
        "new",
        "want_join",
        3,
    )
    assert (ch.role_main, ch.purpose, ch.analyze_only) == ("Аналитик", "x", False)
    stored = db.scalar(select(ChannelInvite.invite_enc).where(ChannelInvite.channel_id == ch.id))
    assert stored and INVITE not in stored
    assert read_invite(db, ch) == INVITE
    assert INVITE not in client.get("/channels").text
    assert INVITE not in client.get(f"/channels/{ch.id}").text


def test_add_channel_by_invite_quick_analysis_opens_channel(client, db):
    response = client.post("/channels", data={"username": f"t.me/+{INVITE}", "mode": "analyze"})

    ch = db.scalar(select(Channel))
    assert response.status_code == 303 and response.headers["location"] == f"/channels/{ch.id}"
    assert (ch.username, ch.analyze_only, ch.subscription) == (None, True, "want_join")


@pytest.mark.parametrize(
    "data",
    [
        {"username": f"t.me/+{INVITE}", "months": "2"},
        {"username": f"t.me/+{INVITE}", "months": "12", "role": "Нет такой роли"},
        {"username": "t.me/+AbC$def!ghij", "months": "12"},
        {"username": "t.me/+79991234567", "months": "12"},
    ],
)
def test_add_channel_invite_error_does_not_echo_link(client, db, data):
    response = client.post("/channels", data=data)

    assert response.status_code == 400 and 'class="status fail"' in response.text
    secret = data["username"].split("+", 1)[1]
    assert secret not in response.text
    assert 'name="username" value=""' in response.text
    assert db.scalar(select(Channel)) is None and db.scalar(select(ChannelInvite)) is None


def test_add_form_placeholder_mentions_links(client):
    assert 'placeholder="@channel или t.me/+…"' in client.get("/channels").text


# --- subscription badge and retry ---

SUB_LABELS = {
    "none": "нет",
    "want_join": "подписываюсь…",
    "joined": "подписан",
    "pending": "заявка отправлена",
    "want_leave": "отписываюсь…",
    "error": f"ошибка: {SUB_ERR_INVITE}",
}
RETRY = ">Повторить</button>"


def private_channel(db: Session, tg_id=1, invite: str | None = INVITE, **kw) -> Channel:
    values = {"username": None, "subscription": "error", "subscription_error": SUB_ERR_INVITE}
    ch = make_channel(db, tg_id, **(values | kw))
    if invite is not None:
        save_invite(db, ch, invite)
        db.commit()
    return ch


@pytest.mark.parametrize(("state", "label"), SUB_LABELS.items())
def test_subscription_label_in_list_and_card(client, db, state, label):
    error = SUB_ERR_INVITE if state == "error" else None
    ch = make_channel(db, 1, subscription=state, subscription_error=error)

    assert subscription_label(state, error) == label
    for html in (client.get("/channels").text, client.get(f"/channels/{ch.id}").text):
        assert f">{label}</span>" in html
        assert (RETRY in html) == (state == "error")
        assert "ссылка:" not in html  # public channel


def test_list_has_subscription_column(client, db):
    make_channel(db, 1)

    assert "<th>Подписка</th>" in client.get("/channels").text


def test_private_channel_shows_link_state_never_the_link(client, db):
    ok = private_channel(db, 1, title="Закрытый 1")
    broken = private_channel(db, 2, invite=None, title="Закрытый 2")
    db.add(ChannelInvite(channel_id=broken.id, invite_enc="not-a-fernet-token"))
    db.commit()

    pages = [
        client.get("/channels").text,
        client.get(f"/channels/{ok.id}").text,
        client.get(f"/channels/{broken.id}").text,
    ]

    assert "ссылка: задана" in pages[0] and "ссылка: не читается" in pages[0]
    assert "ссылка: задана" in pages[1] and "ссылка: не читается" in pages[2]
    for html in pages:
        assert INVITE not in html and "not-a-fernet-token" not in html
        assert '<input type="password" name="invite"' in html
        assert 'name="invite" value' not in html


def test_retry_htmx_returns_the_row(client, db):
    ch = make_channel(db, 1, subscription="error", subscription_error=SUB_ERR_PRIVATE)

    response = client.post(f"/channels/{ch.id}/subscription/retry", headers=HTMX)

    assert response.status_code == 200 and response.text.lstrip().startswith("<tr>")
    assert ">подписываюсь…</span>" in response.text and RETRY not in response.text
    db.refresh(ch)
    assert (ch.subscription, ch.subscription_error) == ("want_join", None)


def test_retry_form_with_new_link_redirects_to_the_card(client, db):
    ch = private_channel(db, 1)
    new = "NewHash_987-abc"

    response = client.post(
        f"/channels/{ch.id}/subscription/retry",
        data={"invite": f"https://t.me/+{new}", "next": f"/channels/{ch.id}"},
    )

    assert response.status_code == 303 and response.headers["location"] == f"/channels/{ch.id}"
    db.refresh(ch)
    assert ch.subscription == "want_join" and read_invite(db, ch) == new
    assert new not in client.get(f"/channels/{ch.id}").text
    assert new not in client.get("/channels").text


def test_retry_without_link_keeps_the_stored_one(client, db):
    ch = private_channel(db, 1)

    response = client.post(f"/channels/{ch.id}/subscription/retry", data={"invite": ""})

    assert response.status_code == 303 and response.headers["location"] == "/channels"
    db.refresh(ch)
    assert ch.subscription == "want_join" and read_invite(db, ch) == INVITE


@pytest.mark.parametrize("state", ["none", "want_join", "joined", "pending", "want_leave"])
def test_retry_not_from_error_is_400(client, db, state):
    ch = make_channel(db, 1, subscription=state)

    row = client.post(f"/channels/{ch.id}/subscription/retry", headers=HTMX)
    page = client.post(f"/channels/{ch.id}/subscription/retry")

    for response in (row, page):
        assert response.status_code == 400
        assert "Повторить можно только подписку с ошибкой." in response.text
    db.refresh(ch)
    assert ch.subscription == state


def test_retry_with_bad_link_is_400_and_not_echoed(client, db):
    ch = private_channel(db, 1)
    bad = "t.me/+AbC$def!ghij"

    response = client.post(
        f"/channels/{ch.id}/subscription/retry", data={"invite": bad}, headers=HTMX
    )

    assert response.status_code == 400 and 'class="status fail"' in response.text
    assert "AbC$def" not in response.text and INVITE not in response.text
    db.refresh(ch)
    assert ch.subscription == "error" and read_invite(db, ch) == INVITE


def test_retry_unknown_channel_is_404(client):
    assert client.post("/channels/999999/subscription/retry").status_code == 404


def test_web_app_does_not_import_telethon():
    code = "import web.app, sys; assert 'telethon' not in sys.modules"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


# --- channel page and feed ---


def test_channel_page_header_and_feed(client, db):
    ch = make_channel(
        db, 1, description="Про нефть", role_main="Аналитик", purpose="Цена нефти", status="paused"
    )
    make_post(db, ch, 1, "Первый\nпост", date=datetime(2026, 1, 1, 21, 30, tzinfo=UTC), views=1234)
    make_post(db, ch, 2, "Второй пост <b>x</b>", date=datetime(2026, 1, 3, 8, 0, tzinfo=UTC))

    html = client.get(f"/channels/{ch.id}").text

    assert "Канал 1" in html and "Про нефть" in html and "Аналитик" in html
    assert "Цена нефти" in html and "на паузе" in html
    assert "02.01.2026 01:30" in html and "1234" in html
    assert "https://t.me/chan1/1" in html
    assert "Первый\nпост" in html  # line break kept (CSS pre-wrap)
    assert "&lt;b&gt;x&lt;/b&gt;" in html  # escaped
    assert html.index("Второй пост") < html.index("Первый")  # newest first
    assert 'hx-get="/channels/' in html and "<html" in html


def test_channel_not_found(client):
    assert client.get("/channels/9999").status_code == 404
    assert client.get("/channels/9999/posts").status_code == 404


def test_long_text_is_clipped(client, db):
    ch = make_channel(db)
    make_post(db, ch, 1, "а" * 2000)

    html = client.get(f"/channels/{ch.id}").text

    assert "а" * 1500 + "…" in html
    assert "а" * 1501 not in html


def test_pagination_50_per_page(client, db):
    ch = make_channel(db)
    for n in range(1, 121):
        make_post(db, ch, n, f"post number {n}")

    page1 = client.get(f"/channels/{ch.id}").text
    page2 = client.get(f"/channels/{ch.id}?page=2").text
    page3 = client.get(f"/channels/{ch.id}?page=3").text

    assert page1.count('class="post"') == 50 and page2.count('class="post"') == 50
    assert page3.count('class="post"') == 20
    assert "post number 120<" in page1 and "post number 70<" in page2
    assert "post number 1<" in page3
    assert "page=2" in page1 and "Новее" not in page1
    assert "Новее" in page2 and "Старее" in page2
    assert "Старее" not in page3


def test_search_finds_russian_and_english_words(client, db):
    ch = make_channel(db)
    make_post(db, ch, 1, "Нефть подорожала на мировом рынке")
    make_post(db, ch, 2, "Oil prices are rising again")
    make_post(db, ch, 3, "Совсем другая новость")

    ru = client.get(f"/channels/{ch.id}", params={"q": "нефти"}).text  # other word form
    en = client.get(f"/channels/{ch.id}", params={"q": "price"}).text
    none = client.get(f"/channels/{ch.id}", params={"q": "газ"}).text

    assert "Нефть подорожала" in ru and "Oil prices" not in ru and "Совсем другая" not in ru
    assert "Oil prices" in en and "Нефть подорожала" not in en
    assert "Постов не найдено" in none


def test_htmx_partial_returns_only_the_feed_and_same_filters(client, db):
    ch = make_channel(db)
    make_post(db, ch, 1, "Нефть подорожала")
    make_post(db, ch, 2, "Совсем другая новость")

    response = client.get(
        f"/channels/{ch.id}/posts", params={"q": "нефть"}, headers={"HX-Request": "true"}
    )

    assert "<html" not in response.text and "<form" not in response.text
    assert "Нефть подорожала" in response.text and "Совсем другая" not in response.text


def test_pagination_links_keep_filters(client, db):
    ch = make_channel(db)
    for n in range(1, 61):
        make_post(db, ch, n, "нефть")

    html = client.get(
        f"/channels/{ch.id}/posts", params={"q": "нефть", "date_from": "2025-12-01"}
    ).text

    assert (
        f"/channels/{ch.id}/posts?q=%D0%BD%D0%B5%D1%84%D1%82%D1%8C&amp;date_from=2025-12-01&amp;page=2"
        in html
    )


def test_date_filter_uses_tbilisi_days_inclusive(client, db):
    ch = make_channel(db)
    # 10:00 UTC on Jan 1 = Jan 1 in Tbilisi; 21:30 UTC on Jan 1 = 01:30 on Jan 2 in Tbilisi.
    make_post(db, ch, 1, "early post", date=datetime(2026, 1, 1, 10, 0, tzinfo=UTC))
    make_post(db, ch, 2, "late post", date=datetime(2026, 1, 1, 21, 30, tzinfo=UTC))
    make_post(db, ch, 3, "next day post", date=datetime(2026, 1, 3, 10, 0, tzinfo=UTC))
    url = f"/channels/{ch.id}"

    only_jan1 = client.get(url, params={"date_from": "2026-01-01", "date_to": "2026-01-01"}).text
    from_jan2 = client.get(url, params={"date_from": "2026-01-02"}).text
    until_jan2 = client.get(url, params={"date_to": "2026-01-02"}).text

    assert "early post" in only_jan1 and "late post" not in only_jan1
    assert "early post" not in from_jan2 and "late post" in from_jan2 and "next day" in from_jan2
    assert "early post" in until_jan2 and "late post" in until_jan2 and "next day" not in until_jan2


def test_bad_date_and_empty_params_are_tolerated(client, db):
    ch = make_channel(db)
    make_post(db, ch, 1, "some post")

    html = client.get(
        f"/channels/{ch.id}", params={"date_from": "вчера", "date_to": "", "q": ""}
    ).text

    assert "ожидается дата" in html and "some post" in html


# --- feed filters: forecast / topic / reviewed (current extraction only) ---


def add_extraction(db: Session, post: Post, topics=("politics",), forecast=False, **kw):
    if db.get(PromptSnapshot, "h") is None:
        db.add(PromptSnapshot(hash="h", text="prefix"))
        db.flush()
    row = Extraction(
        post_id=post.id,
        snapshot_hash="h",
        model="m",
        data={"topics": list(topics), "claims": []},
        **kw,
    )
    db.add(row)
    db.flush()
    if forecast:
        db.add(Forecast(post_id=post.id, extraction_id=row.id, claim_local_id="c1", text="f"))
    db.commit()
    return row


def feed_posts(client, channel, **params) -> str:
    return client.get(f"/channels/{channel.id}", params=params).text


@pytest.fixture
def filter_feed(db):
    """A: forecast, energy. B: reviewed, politics. C: forecast, reviewed, energy. D: none."""
    ch = make_channel(db)
    posts = {name: make_post(db, ch, n, f"post {name}") for n, name in enumerate("ABCD", 1)}
    add_extraction(db, posts["A"], ["energy_commodities"], forecast=True)
    add_extraction(db, posts["B"], ["politics"], review="ok")
    add_extraction(db, posts["C"], ["energy_commodities", "other"], forecast=True, review="wrong")
    return ch


def shown(html: str) -> str:
    return "".join(name for name in "ABCD" if f"post {name}<" in html)


def test_filter_forecast(client, filter_feed):
    assert shown(feed_posts(client, filter_feed, forecast="1")) == "AC"


def test_filter_topic(client, filter_feed):
    assert shown(feed_posts(client, filter_feed, topic="energy_commodities")) == "AC"
    assert shown(feed_posts(client, filter_feed, topic="politics")) == "B"
    assert shown(feed_posts(client, filter_feed, topic="other")) == "C"
    assert shown(feed_posts(client, filter_feed, topic="war_security")) == ""


def test_filter_reviewed(client, filter_feed):
    assert shown(feed_posts(client, filter_feed, reviewed="1")) == "BC"


def test_filters_combine_and_with_search(client, filter_feed):
    assert shown(feed_posts(client, filter_feed, forecast="1", reviewed="1")) == "C"
    assert shown(feed_posts(client, filter_feed, forecast="1", topic="energy_commodities")) == "AC"
    assert shown(feed_posts(client, filter_feed, topic="politics", forecast="1")) == ""
    assert shown(feed_posts(client, filter_feed, reviewed="1", topic="other", q="post")) == "C"
    assert shown(feed_posts(client, filter_feed, forecast="1", q="post -C")) == "A"


def test_no_filters_and_empty_values_show_all(client, filter_feed):
    assert shown(feed_posts(client, filter_feed)) == "ABCD"
    assert shown(feed_posts(client, filter_feed, forecast="", topic="", reviewed="")) == "ABCD"


def test_unknown_topic_is_ignored(client, filter_feed):
    response = client.get(f"/channels/{filter_feed.id}", params={"topic": "nope"})

    assert response.status_code == 200
    assert shown(response.text) == "ABCD"


def test_filters_use_only_current_extraction_and_do_not_duplicate_posts(client, db):
    ch = make_channel(db)
    post = make_post(db, ch, 1, "post A")
    # Old extraction had a forecast, topic and review; the current one has none of them.
    add_extraction(db, post, ["energy_commodities"], forecast=True, review="ok", is_current=False)
    add_extraction(db, post, ["politics"])

    for params in ({"forecast": "1"}, {"reviewed": "1"}, {"topic": "energy_commodities"}):
        assert "Постов не найдено" in feed_posts(client, ch, **params)
    assert feed_posts(client, ch, topic="politics").count('class="post"') == 1

    # Two forecasts in one current extraction must not duplicate the post.
    other = make_post(db, ch, 2, "post B")
    row = add_extraction(db, other, forecast=True)
    db.add(Forecast(post_id=other.id, extraction_id=row.id, claim_local_id="c2", text="g"))
    db.commit()
    assert feed_posts(client, ch, forecast="1").count('class="post"') == 1


def test_filters_are_scoped_to_the_channel(client, db):
    ch, other = make_channel(db, 1), make_channel(db, 2)
    add_extraction(db, make_post(db, ch, 1, "post A"), forecast=True)
    add_extraction(db, make_post(db, other, 1, "post B"), forecast=True)

    assert shown(feed_posts(client, ch, forecast="1")) == "A"


def test_form_reflects_filters(client, db):
    ch = make_channel(db)

    html = feed_posts(client, ch, forecast="1", reviewed="1", topic="politics")

    assert 'name="forecast" value="1" checked' in html
    assert 'name="reviewed" value="1" checked' in html
    assert '<option value="politics" selected>' in html
    assert "Любая тема" in html and "Есть прогноз" in html and "С отметкой" in html
    plain = feed_posts(client, ch)
    assert "checked" not in plain and " selected>" not in plain


def test_pagination_links_keep_extraction_filters(client, db):
    ch = make_channel(db)
    for n in range(1, 61):
        add_extraction(db, make_post(db, ch, n, "нефть"), ["politics"], forecast=True, review="ok")

    html = client.get(
        f"/channels/{ch.id}/posts",
        params={"forecast": "1", "topic": "politics", "reviewed": "1"},
    ).text

    assert html.count('class="post"') == 50
    assert (
        f"/channels/{ch.id}/posts?forecast=1&amp;topic=politics&amp;reviewed=1&amp;page=2" in html
    )
    page2 = client.get(
        f"/channels/{ch.id}/posts",
        params={"forecast": "1", "topic": "politics", "reviewed": "1", "page": 2},
    ).text
    assert page2.count('class="post"') == 10
    assert "forecast=1&amp;topic=politics&amp;reviewed=1" in page2  # link back keeps filters


# --- quick analysis: form, review page, approve / reject ---

COUNTS = {"1": 100, "3": 300, "6": 600, "12": 1200}
SUGGESTION = {
    "role": "Аналитик",
    "topics": ["energy_commodities", "politics"],
    "side": "нейтральная",
    "purpose": "Следить за нефтью",
    "comment": "Пишет про нефть",
    "cost_usd": 0.001,
    "model": "deepseek-flash",
}


def make_review(db: Session, suggestion=SUGGESTION, counts=COUNTS, **kw) -> Channel:
    quick = {"counts": counts, "sample": ["пост"], "suggestion": suggestion}
    return make_channel(db, 1, status="review", analyze_only=True, quick=quick, **kw)


def test_analyze_button_queues_analyze_only_and_redirects_to_channel(client, db):
    response = client.post(
        "/channels", data={"username": "@Chan", "months": "3", "mode": "analyze", "role": ""}
    )

    ch = db.scalar(select(Channel))
    assert response.status_code == 303 and response.headers["location"] == f"/channels/{ch.id}"
    assert (ch.status, ch.analyze_only, ch.backfill_months) == ("new", True, 12)


def test_direct_add_still_works(client, db):
    response = client.post(
        "/channels", data={"username": "@Chan", "months": "6", "mode": "add", "role": "Аналитик"}
    )

    ch = db.scalar(select(Channel))
    assert response.status_code == 303 and response.headers["location"] == "/channels"
    assert (ch.status, ch.analyze_only, ch.backfill_months) == ("new", False, 6)


def test_add_form_has_both_buttons(client):
    html = client.get("/channels").text

    assert 'name="mode" value="add"' in html and 'name="mode" value="analyze"' in html


def test_analyze_duplicate_shows_message(client, db):
    make_channel(db, 1, username="chan", status="active")

    response = client.post("/channels", data={"username": "chan", "mode": "analyze"})

    assert response.status_code == 200 and "уже добавлен" in response.text


def test_list_labels_review_and_analyze_only(client, db):
    review = make_review(db)
    make_channel(db, None, username="newone", status="new", analyze_only=True)

    html = client.get("/channels").text

    assert status_label("review") == "ждёт решения"
    assert f'href="/channels/{review.id}">ждёт решения</a>' in html
    assert "ожидает воркера (быстрый анализ)" in html


def test_review_page_polls_until_suggestion_appears(client, db):
    ch = make_channel(db, 1, status="review", quick={"counts": COUNTS, "suggestion": None})

    page = client.get(f"/channels/{ch.id}").text
    fragment = client.get(f"/channels/{ch.id}/review").text

    for html in (page, fragment):
        assert "Анализ…" in html
        assert f'hx-get="/channels/{ch.id}/review"' in html and "every 5s" in html
    assert "<html" in page and "<html" not in fragment

    ch.quick = {"counts": COUNTS, "suggestion": SUGGESTION}
    db.commit()
    done = client.get(f"/channels/{ch.id}/review").text
    assert "every 5s" not in done and "Анализ…" not in done and "Следить за нефтью" in done


def test_review_form_prefilled_with_suggestion(client, db):
    ch = make_review(db)

    html = client.get(f"/channels/{ch.id}").text

    assert '<option value="Аналитик" selected>' in html
    assert "Следить за нефтью" in html and "нейтральная" in html and "Пишет про нефть" in html
    assert "Энергия и сырьё, Политика" in html
    for count in (100, 300, 600, 1200):
        assert f"{count} сообщ." in html
    assert "≈ $0.0500" in html  # 100 posts x the fallback 0.0005 $
    assert "≈ $0.6000" in html  # 1200 posts
    assert 'value="12" checked' in html


def test_review_form_without_sample_and_unknown_counts(client, db):
    ch = make_review(db, suggestion={"no_sample": True}, counts={"1": None, "3": 5})

    html = client.get(f"/channels/{ch.id}").text

    assert "рекомендаций нет" in html and " selected>" not in html
    assert "1 месяц: —," in html and "разбор ≈ —" in html
    assert "3 месяца: 5 сообщ." in html


def test_review_author_input_wins_over_suggestion(client, db):
    set_setting(db, "roles", ["Аналитик", "Новости"])
    db.commit()
    ch = make_review(db, role_main="Новости", purpose="Мой интерес")

    html = client.get(f"/channels/{ch.id}").text

    assert '<option value="Новости" selected>' in html and "Мой интерес" in html


ERROR_MARK = {
    "error": "Модель ответила неверно дважды: не JSON",
    "failed_at": "2026-11-01T10:00:00+00:00",
}


def test_review_page_shows_error_time_and_retry_button(client, db):
    ch = make_review(db, suggestion=ERROR_MARK)

    page = client.get(f"/channels/{ch.id}").text
    fragment = client.get(f"/channels/{ch.id}/review").text

    for html in (page, fragment):
        assert "Модель ответила неверно дважды: не JSON" in html
        assert "01.11.2026 14:00" in html  # Asia/Tbilisi
        assert f'hx-post="/channels/{ch.id}/quick/retry"' in html and "Повторить анализ" in html
        assert "every 5s" not in html and "Анализ…" not in html
        assert 'name="months"' in html  # the author can still decide without advice
        assert "Темы (по мнению модели)" not in html


def test_quick_retry_clears_mark_and_keeps_rest(client, db):
    ch = make_review(db, suggestion=ERROR_MARK)

    response = client.post(f"/channels/{ch.id}/quick/retry")

    assert response.status_code == 200
    assert "Анализ…" in response.text and "Повторить анализ" not in response.text
    db.expire_all()
    ch = db.get(Channel, ch.id)
    assert ch.quick["suggestion"] is None
    assert ch.quick["counts"] == COUNTS and ch.quick["sample"] == ["пост"]


def test_quick_retry_not_in_review_is_400(client, db):
    ch = make_channel(db, 1, status="active", quick={"suggestion": ERROR_MARK})

    response = client.post(f"/channels/{ch.id}/quick/retry")

    assert response.status_code == 400
    db.expire_all()
    assert db.get(Channel, ch.id).quick["suggestion"] == ERROR_MARK
    assert client.post("/channels/99999/quick/retry").status_code == 404


def test_approve_and_reject_work_with_error_mark(client, db):
    ch = make_review(db, suggestion=ERROR_MARK)

    approve = client.post(f"/channels/{ch.id}/approve", data={"months": "3", "role": ""})

    assert approve.status_code == 303
    db.expire_all()
    assert db.get(Channel, ch.id).status == "backfill"
    other = make_channel(db, 2, status="review", quick={"counts": COUNTS, "suggestion": ERROR_MARK})
    assert client.post(f"/channels/{other.id}/reject").status_code == 303


def test_period_options_estimate_uses_average_price(db):
    from web.routes.channels import period_options

    ch = make_review(db, counts={"1": 10, "3": None, "6": 0, "12": 20})
    db.add(
        LlmUsage(
            ts=datetime.now(UTC),
            purpose="extraction",
            priority="daily",
            model="m",
            model_id=seed_model_id(db),
            cost_usd=0.4,
            items=100,
        )
    )
    db.commit()

    options = {o["months"]: o for o in period_options(db, ch)}

    assert options[1]["cost"] == pytest.approx(0.04)
    assert options[3]["count"] is None and options[3]["cost"] is None
    assert options[6]["cost"] == 0
    assert options[12]["cost"] == pytest.approx(0.08)


def test_approve_moves_review_to_backfill(client, db):
    ch = make_review(db)

    response = client.post(
        f"/channels/{ch.id}/approve",
        data={"months": "3", "role": "Аналитик", "purpose": " Нефть "},
    )

    assert response.status_code == 303 and response.headers["location"] == "/channels"
    db.refresh(ch)
    assert (ch.status, ch.backfill_months, ch.backfill_total) == ("backfill", 3, 300)
    assert (ch.role_main, ch.purpose, ch.analyze_only) == ("Аналитик", "Нефть", False)
    assert ch.backfill_since is not None


@pytest.mark.parametrize(
    ("data", "text"),
    [
        ({"months": "2", "role": "Аналитик"}, "Период истории должен быть"),
        ({"months": "3", "role": "Нет такой роли"}, "Такой роли нет"),
        ({"months": "3", "purpose": "я" * 201}, "Цель не длиннее 200"),
    ],
)
def test_approve_validation_keeps_form(client, db, data, text):
    ch = make_review(db)

    response = client.post(f"/channels/{ch.id}/approve", data=data)

    assert response.status_code == 400
    assert 'class="status fail"' in response.text and text in response.text
    assert '<button type="submit">Добавить</button>' in response.text  # the form stays
    db.refresh(ch)
    assert ch.status == "review"


def test_approve_wrong_status_is_400(client, db):
    ch = make_channel(db, 1, status="active")

    response = client.post(f"/channels/{ch.id}/approve", data={"months": "3"})

    assert response.status_code == 400 and "не ожидает решения" in response.text
    db.refresh(ch)
    assert ch.status == "active"


def test_reject_moves_review_to_rejected(client, db):
    ch = make_review(db)

    response = client.post(f"/channels/{ch.id}/reject")

    assert response.status_code == 303 and response.headers["location"] == "/channels"
    db.refresh(ch)
    assert ch.status == "rejected"
    assert client.post(f"/channels/{ch.id}/reject").status_code == 400


def test_review_routes_404(client):
    assert client.get("/channels/9999/review").status_code == 404
    assert client.post("/channels/9999/approve", data={"months": "3"}).status_code == 404
    assert client.post("/channels/9999/reject").status_code == 404


# --- progress block ---


def test_progress_both_stages_percent(client, db):
    ch = make_channel(db, 1, status="backfill", backfill_done=50, backfill_total=200)
    for n, status in enumerate(["new", "new", "done", "skipped", "error", "new", "done", "new"], 1):
        make_post(db, ch, n, status=status)

    response = client.get(f"/channels/{ch.id}/progress")

    assert response.status_code == 200
    html = response.text
    assert 'value="25"' in html and "25%" in html  # history 50 of 200
    assert 'value="50"' in html and "50%" in html  # extraction: 4 of 8 posts are not new
    assert f'hx-get="/channels/{ch.id}/progress"' in html and "every 5s" in html


def test_progress_unknown_history_total(client, db):
    ch = make_channel(db, 1, status="new", backfill_total=None)

    html = client.get(f"/channels/{ch.id}/progress").text

    assert "ожидает данных" in html
    assert 'value="0"' in html  # extraction without posts while history is not finished
    assert "every 5s" in html


def test_progress_stops_polling_at_100_on_both(client, db):
    ch = make_channel(db, 1, status="active")
    make_post(db, ch, 1, status="done")
    make_post(db, ch, 2, status="skipped")

    html = client.get(f"/channels/{ch.id}/progress").text

    assert html.count('value="100"') == 2
    assert "hx-get" not in html and "every 5s" not in html


def test_progress_keeps_polling_while_extraction_lags(client, db):
    ch = make_channel(db, 1, status="active")
    make_post(db, ch, 1, status="done")
    make_post(db, ch, 2, status="new")

    html = client.get(f"/channels/{ch.id}/progress").text

    assert 'value="100"' in html and 'value="50"' in html
    assert "every 5s" in html


def test_progress_finished_history_without_posts_is_complete(client, db):
    ch = make_channel(db, 1, status="active")

    html = client.get(f"/channels/{ch.id}/progress").text

    assert html.count('value="100"') == 2 and "every 5s" not in html


def test_progress_paused_channel_is_not_polled(client, db):
    ch = make_channel(db, 1, status="paused", backfill_done=10, backfill_total=100)
    make_post(db, ch, 1, status="new")

    html = client.get(f"/channels/{ch.id}/progress").text

    assert 'value="10"' in html and 'value="0"' in html
    assert "every 5s" not in html


def test_progress_ignores_other_channels_posts(client, db):
    ch = make_channel(db, 1, status="active")
    other = make_channel(db, 2, status="active")
    make_post(db, ch, 1, status="new")
    make_post(db, other, 1, status="done")

    html = client.get(f"/channels/{ch.id}/progress").text

    assert 'value="0"' in html


def test_channel_page_includes_progress_block(client, db):
    ch = make_channel(db, 1, status="backfill", backfill_done=1, backfill_total=2)
    make_post(db, ch, 1, status="done")

    html = client.get(f"/channels/{ch.id}").text

    assert 'id="channel-progress"' in html and "Сбор истории" in html and "Извлечение" in html
    assert 'value="50"' in html and 'value="100"' in html


def test_progress_shows_loaded_messages_while_backfill(client, db):
    ch = make_channel(db, 1, status="backfill", backfill_done=1200, backfill_total=5000)

    html = client.get(f"/channels/{ch.id}/progress").text

    assert "загружено 1200 из ~5000 сообщений" in html and "идёт загрузка" in html


def test_progress_loaded_without_total_shows_only_count(client, db):
    ch = make_channel(db, 1, status="backfill", backfill_done=700, backfill_total=None)

    html = client.get(f"/channels/{ch.id}/progress").text

    assert "загружено 700 сообщений" in html and "из ~" not in html
    assert "идёт загрузка" in html


def test_progress_active_channel_has_no_loading_mark(client, db):
    ch = make_channel(db, 1, status="active", backfill_done=5000, backfill_total=5000)

    html = client.get(f"/channels/{ch.id}").text

    assert "идёт загрузка" not in html and "загружено" not in html


def test_progress_paused_unfinished_shows_count_without_loading_mark(client, db):
    ch = make_channel(db, 1, status="paused", backfill_done=10, backfill_total=100)

    html = client.get(f"/channels/{ch.id}/progress").text

    assert "загружено 10 из ~100 сообщений" in html and "идёт загрузка" not in html


def test_list_row_shows_loaded_messages(client, db):
    make_channel(db, 1, status="backfill", backfill_done=1200, backfill_total=5000)
    make_channel(db, 2, status="active", backfill_done=300, backfill_total=300)

    html = client.get("/channels").text
    rows = {
        row.split("</a>")[0].split(">")[-1]: row for row in html.split("<tr>")[1:] if "<a " in row
    }

    assert "1200 из ~5000" in rows["Канал 1"] and "идёт загрузка" in rows["Канал 1"]
    assert "из ~" not in rows["Канал 2"] and "идёт загрузка" not in rows["Канал 2"]


def test_progress_404(client):
    assert client.get("/channels/9999/progress").status_code == 404


# --- Channel profile block (8.8) ---

PROFILE_ROLES = ["Аналитик", "Инсайдер"]


class FakeLLM:
    """Returns scripted answers (dict, or an exception to raise) one per call."""

    def __init__(self, *script, cost=0.002):
        self.script = list(script)
        self.cost = cost
        self.calls: list[dict] = []

    def __call__(self, session, **kwargs):
        self.calls.append(kwargs)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return LLMResult(text="", data=item, cost_usd=self.cost, model="fake-model")


def use_llm(llm) -> None:
    app.dependency_overrides[get_llm] = lambda: llm


@pytest.fixture
def profile_ready(db):
    """Active profile prompt, the role list and a snapshot for extractions."""
    db.execute(update(Prompt).where(Prompt.kind == "profile").values(is_active=False))
    db.add(Prompt(kind="profile", version=9001, text="ПРОМПТ ПРОФИЛЯ", is_active=True))
    if db.get(PromptSnapshot, "profile-web") is None:
        db.add(PromptSnapshot(hash="profile-web", text="p"))
    set_setting(db, "roles", PROFILE_ROLES)
    db.commit()
    return db


def analyzed_post(db: Session, channel: Channel, n: int) -> Post:
    post = make_post(db, channel, n, status="done")
    db.add(
        Extraction(
            post_id=post.id,
            snapshot_hash="profile-web",
            model="fake",
            data={"post_id": post.id, "summary": f"итог {n}"},
            is_current=True,
        )
    )
    db.commit()
    return post


def good_answer(post: Post, **kw) -> dict:
    return {
        "actual_role": "Новостной пересказ",
        "verdict": "partial",
        "suggested_role": "Инсайдер",
        "text": "Канал в основном пересказывает новости.",
        "strengths": ["быстро"],
        "weaknesses": ["нет источников"],
        "examples": [{"post_id": post.id, "note": "типичный пересказ"}],
    } | kw


def stored_profile(**answer_kw) -> dict:
    example = {"post_id": 1, "url": "https://t.me/x/5", "note": "пример"}
    answer = {
        "actual_role": "Пересказ",
        "verdict": "partial",
        "suggested_role": "Инсайдер",
        "text": "Сохранённый вывод.",
        "strengths": ["быстро"],
        "weaknesses": ["нет источников"],
        "examples": [example],
    } | answer_kw
    stats = {
        "posts": 12,
        "first_post": "2026-01-01T00:00:00+00:00",
        "last_post": "2026-01-11T00:00:00+00:00",
        "posts_per_day": 1.2,
        "reposts": 3,
        "repost_share": 0.25,
        "ad_posts": 1,
        "ad_share": 0.0833,
        "skipped_posts": 2,
        "skipped_share": 0.1667,
        "extracted_posts": 9,
        "topics": [{"name": "politics", "posts": 5}],
        "countries": [{"name": "US", "posts": 4}],
        "forecasts": 2,
        "quote_ok_share": 0.9,
        "metrics": [
            {"code": "tone", "name": "Тон", "type": "scale", "n": 8, "avg": 1.5},
            {"code": "opinion", "name": "Мнение", "type": "boolean", "n": 8, "share": 0.5},
        ],
    }
    return {
        "stats": stats,
        "answer": answer,
        "sample_ids": [],
        "model": "fake-model",
        "cost_usd": 0.001,
    }


def test_page_without_profile_offers_rebuild(client, profile_ready):
    ch = make_channel(profile_ready, 1, role_main="Аналитик")

    html = client.get(f"/channels/{ch.id}").text

    assert 'id="channel-profile"' in html and "Профиль ещё не построен" in html
    assert f"/channels/{ch.id}/profile/rebuild" in html and "Пересчитать профиль" in html
    assert "Принять роль" not in html
    assert f"/channels/{ch.id}/profile/set-role" in html


def test_page_shows_profile_stats_text_verdict_and_example_links(client, profile_ready):
    ch = make_channel(profile_ready, 1, role_main="Аналитик")
    ch.profile = stored_profile()
    ch.profile_text = "Сохранённый вывод."
    ch.profile_verdict = "partial"
    ch.profile_updated_at = datetime(2026, 5, 1, 9, 0, tzinfo=UTC)
    profile_ready.commit()

    html = client.get(f"/channels/{ch.id}").text

    assert "Сохранённый вывод." in html and "роль подтверждается частично" in html
    assert "Постов: <b>12</b>" in html and "1.2 в день" in html
    assert "Репостов: 3 (25%)" in html and "прогнозов: 2" in html and "цитаты найдены в 90%" in html
    assert "politics (5)" in html and "US (4)" in html
    assert "Тон:" in html and "среднее 1.5" in html and "доля «да» 50%" in html
    assert "быстро" in html and "нет источников" in html
    assert '<a href="https://t.me/x/5"' in html and "пример" in html
    assert "01.05.2026 13:00" in html  # Tbilisi time
    assert "Принять роль «Инсайдер»" in html


def test_profile_renders_new_media_edit_delete_stats_and_old_profile(client, profile_ready):
    ch = make_channel(profile_ready, 1, role_main="Аналитик")
    ch.profile = stored_profile()  # saved before the new keys: no media/edited/deleted
    profile_ready.commit()

    html = client.get(f"/channels/{ch.id}").text
    assert "Постов: <b>12</b>" in html and "изменены после разбора, удалены: —" in html

    profile = stored_profile()
    profile["stats"] |= {
        "media_only_posts": 3,
        "media_only_share": 0.25,
        "edited_after_extraction_posts": 2,
        "edited_after_extraction_share": 0.1667,
        "deleted_posts": 1,
        "deleted_share": 0.0833,
    }
    ch.profile = profile
    profile_ready.commit()

    html = client.get(f"/channels/{ch.id}").text
    assert "Только с медиа: 3 (25%)" in html
    assert "изменены после разбора: 2 (17%)" in html and "удалены: 1 (8%)" in html


def test_accept_button_hidden_when_suggestion_equals_current_role(client, profile_ready):
    ch = make_channel(profile_ready, 1, role_main="Инсайдер")
    ch.profile = stored_profile()
    profile_ready.commit()

    assert "Принять роль" not in client.get(f"/channels/{ch.id}").text


def test_page_shows_failed_profile_and_stats_only_profile(client, profile_ready):
    ch = make_channel(profile_ready, 1)
    ch.profile = stored_profile() | {"answer": None, "error": "ответ не JSON"}
    profile_ready.commit()
    html = client.get(f"/channels/{ch.id}").text
    assert "Вывод модели не получен: ответ не JSON" in html and "Постов: <b>12</b>" in html

    ch.profile = stored_profile() | {"answer": None}
    profile_ready.commit()
    assert "Нет разобранных постов" in client.get(f"/channels/{ch.id}").text


def test_rebuild_builds_profile_and_shows_it(client, profile_ready):
    ch = make_channel(profile_ready, 1, role_main="Аналитик")
    post = analyzed_post(profile_ready, ch, 1)
    llm = FakeLLM(good_answer(post))
    use_llm(llm)

    response = client.post(f"/channels/{ch.id}/profile/rebuild")

    assert response.status_code == 200
    assert "Профиль пересчитан." in response.text
    assert "Канал в основном пересказывает новости." in response.text
    assert f'href="{post.url}"' in response.text
    assert len(llm.calls) == 1 and llm.calls[0]["purpose"] == "profile"
    profile_ready.refresh(ch)
    assert ch.profile_verdict == "partial"
    assert ch.profile_text == "Канал в основном пересказывает новости."
    assert ch.profile_updated_at is not None
    assert ch.profile["stats"]["posts"] == 1
    assert ch.profile["answer"]["suggested_role"] == "Инсайдер"


def test_rebuild_twice_overwrites_one_profile(client, profile_ready):
    ch = make_channel(profile_ready, 1, role_main="Аналитик")
    post = analyzed_post(profile_ready, ch, 1)
    use_llm(FakeLLM(good_answer(post), good_answer(post, text="Второй вывод.")))

    client.post(f"/channels/{ch.id}/profile/rebuild")
    client.post(f"/channels/{ch.id}/profile/rebuild")

    profile_ready.refresh(ch)
    assert ch.profile_text == "Второй вывод."


def test_rebuild_without_analyzed_posts_makes_no_call(client, profile_ready):
    ch = make_channel(profile_ready, 1)
    llm = FakeLLM()
    use_llm(llm)

    response = client.post(f"/channels/{ch.id}/profile/rebuild")

    assert response.status_code == 200 and "Профиль пересчитан." in response.text
    assert llm.calls == []
    profile_ready.refresh(ch)
    assert ch.profile["answer"] is None and ch.profile["stats"]["posts"] == 0


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (BudgetExceeded("limit"), "Месячный лимит"),
        (PeakHoursDeferred("peak"), "часы пик"),
        (LLMError("boom"), "Ошибка обращения к LLM: boom"),
    ],
)
def test_rebuild_llm_errors_are_400_and_keep_profile(client, profile_ready, error, text):
    ch = make_channel(profile_ready, 1, role_main="Аналитик")
    analyzed_post(profile_ready, ch, 1)
    ch.profile = stored_profile()
    ch.profile_text = "Старый вывод."
    profile_ready.commit()
    use_llm(FakeLLM(error))

    response = client.post(f"/channels/{ch.id}/profile/rebuild")

    assert response.status_code == 400 and text in response.text
    profile_ready.refresh(ch)
    assert ch.profile_text == "Старый вывод."


def test_rebuild_bad_answer_twice_is_400(client, profile_ready):
    ch = make_channel(profile_ready, 1, role_main="Аналитик")
    analyzed_post(profile_ready, ch, 1)
    llm = FakeLLM({"verdict": "?"}, {"verdict": "?"})
    use_llm(llm)

    response = client.post(f"/channels/{ch.id}/profile/rebuild")

    assert response.status_code == 400 and "неверно дважды подряд" in response.text
    assert len(llm.calls) == 2
    profile_ready.refresh(ch)
    assert ch.profile is None


def test_rebuild_without_active_prompt_is_400(client, profile_ready):
    ch = make_channel(profile_ready, 1, role_main="Аналитик")
    analyzed_post(profile_ready, ch, 1)
    profile_ready.execute(update(Prompt).where(Prompt.kind == "profile").values(is_active=False))
    profile_ready.commit()
    use_llm(FakeLLM())

    response = client.post(f"/channels/{ch.id}/profile/rebuild")

    assert response.status_code == 400 and "Нет активного промпта профиля" in response.text


def test_accept_role_sets_role_main_to_suggested(client, profile_ready):
    ch = make_channel(profile_ready, 1, role_main="Аналитик")
    ch.profile = stored_profile()
    profile_ready.commit()

    response = client.post(f"/channels/{ch.id}/profile/accept-role")

    assert response.status_code == 200 and "Роль канала: «Инсайдер»." in response.text
    profile_ready.refresh(ch)
    assert ch.role_main == "Инсайдер"
    assert "Принять роль" not in response.text


def test_accept_role_without_suggestion_is_400(client, profile_ready):
    ch = make_channel(profile_ready, 1, role_main="Аналитик")
    for profile in (None, stored_profile(suggested_role=None), stored_profile() | {"answer": None}):
        ch.profile = profile
        profile_ready.commit()

        response = client.post(f"/channels/{ch.id}/profile/accept-role")

        assert response.status_code == 400 and "нет предложенной роли" in response.text
        profile_ready.refresh(ch)
        assert ch.role_main == "Аналитик"


def test_accept_role_not_in_settings_is_400(client, profile_ready):
    ch = make_channel(profile_ready, 1, role_main="Аналитик")
    ch.profile = stored_profile(suggested_role="Чужая роль")
    profile_ready.commit()

    response = client.post(f"/channels/{ch.id}/profile/accept-role")

    assert response.status_code == 400 and "Такой роли нет" in response.text
    profile_ready.refresh(ch)
    assert ch.role_main == "Аналитик"


def test_set_role_changes_role_main(client, profile_ready):
    ch = make_channel(profile_ready, 1, role_main="Аналитик")

    response = client.post(f"/channels/{ch.id}/profile/set-role", data={"role": "Инсайдер"})

    assert response.status_code == 200 and "Роль канала: «Инсайдер»." in response.text
    profile_ready.refresh(ch)
    assert ch.role_main == "Инсайдер"


@pytest.mark.parametrize("role", ["", "Чужая роль", "аналитик"])
def test_set_role_outside_list_is_400(client, profile_ready, role):
    ch = make_channel(profile_ready, 1, role_main="Инсайдер")

    response = client.post(f"/channels/{ch.id}/profile/set-role", data={"role": role})

    assert response.status_code == 400 and "Такой роли нет" in response.text
    profile_ready.refresh(ch)
    assert ch.role_main == "Инсайдер"


@pytest.mark.parametrize("action", ["rebuild", "accept-role", "set-role"])
def test_profile_actions_404(client, profile_ready, action):
    use_llm(FakeLLM())
    assert client.post(f"/channels/9999/profile/{action}").status_code == 404


# --- posts with error: reason in the feed and the retry button ---


def make_error_posts(db: Session, ch: Channel, count: int) -> None:
    for n in range(1, count + 1):
        make_post(db, ch, n, status="error", error=f"Причина сбоя {n}")


def test_channel_page_shows_retry_button_with_count(client, db):
    ch = make_channel(db, 1)
    make_error_posts(db, ch, 3)
    make_post(db, ch, 10, status="done")

    text = client.get(f"/channels/{ch.id}").text

    assert "Повторить посты с ошибкой (3)" in text
    assert f'hx-post="/channels/{ch.id}/retry-errors"' in text


def test_channel_page_without_errors_has_no_retry_button(client, db):
    ch = make_channel(db, 1)
    make_post(db, ch, 1, status="done")

    assert "Повторить посты с ошибкой" not in client.get(f"/channels/{ch.id}").text


def test_retry_errors_counts_only_own_channel(client, db):
    ch = make_channel(db, 1)
    other = make_channel(db, 2)
    make_error_posts(db, ch, 1)
    make_error_posts(db, other, 5)

    assert "Повторить посты с ошибкой (1)" in client.get(f"/channels/{ch.id}").text


def test_post_in_feed_shows_error_reason(client, db):
    ch = make_channel(db, 1)
    make_post(db, ch, 1, status="error", error="Запрос отклонён DeepSeek (HTTP 400): плохо")
    make_post(db, ch, 2, status="done")

    for url in (f"/channels/{ch.id}", f"/channels/{ch.id}/posts"):
        text = client.get(url).text
        assert "ошибка" in text
        assert "Запрос отклонён DeepSeek (HTTP 400): плохо" in text


def test_feed_marks_deleted_and_changed_posts(client, db):
    ch = make_channel(db, 1)
    now = datetime(2026, 2, 1, tzinfo=UTC)
    make_post(db, ch, 1, "plain post")
    make_post(db, ch, 2, "gone post", deleted_at=now)
    make_post(db, ch, 3, "edited post", text_changed_at=now)

    for url in (f"/channels/{ch.id}", f"/channels/{ch.id}/posts"):
        html = client.get(url).text
        assert html.count('class="post"') == 3
        assert html.count("удалён") == 1
        assert html.count("изменён") == 1


def test_retry_errors_requeues_posts_and_clears_reason(client, db):
    ch = make_channel(db, 1)
    other = make_channel(db, 2)
    make_error_posts(db, ch, 2)
    foreign = make_post(db, other, 1, status="error", error="чужая")
    done = make_post(db, ch, 10, status="done")

    response = client.post(f"/channels/{ch.id}/retry-errors")

    assert response.status_code == 200
    assert "2 поста поставлены в очередь" in response.text
    assert "Повторить посты с ошибкой" not in response.text
    db.expire_all()
    mine = db.scalars(select(Post).where(Post.channel_id == ch.id, Post.id != done.id)).all()
    assert {p.status for p in mine} == {"new"} and {p.error for p in mine} == {None}
    assert db.get(Post, done.id).status == "done"
    assert db.get(Post, foreign.id).status == "error" and db.get(Post, foreign.id).error == "чужая"


@pytest.mark.parametrize(
    ("count", "phrase"),
    [(1, "1 пост поставлен"), (5, "5 постов поставлены"), (21, "21 пост поставлен")],
)
def test_retry_errors_message_plural(client, db, count, phrase):
    ch = make_channel(db, 1)
    make_error_posts(db, ch, count)

    assert phrase in client.post(f"/channels/{ch.id}/retry-errors").text


def test_retry_errors_without_errors_says_so(client, db):
    ch = make_channel(db, 1)

    response = client.post(f"/channels/{ch.id}/retry-errors")

    assert response.status_code == 200 and "Постов с ошибкой нет." in response.text


def test_retry_errors_unknown_channel_404(client):
    assert client.post("/channels/9999/retry-errors").status_code == 404


# --- channel card ---


def card_setup(db: Session) -> Channel:
    set_setting(db, "roles", ["Аналитик", "Новости"])
    set_setting(db, "schools", ["Реалисты"])
    set_setting(db, "sides", ["Запад", "Восток"])
    db.commit()
    return make_channel(db, role_main="Новости", purpose="old")


def card_form(**kw) -> dict:
    return {
        "role_main": "Аналитик",
        "role_extra": "Новости",
        "purpose": " цель ",
        "side": "запад",
        "school": "Реалисты",
        "side_code": "Запад",
    } | kw


def test_card_save_purpose_length_limit(client, db):
    ch = card_setup(db)

    ok = client.post(f"/channels/{ch.id}/card", data=card_form(purpose="я" * CHANNEL_PURPOSE_MAX))
    assert ok.status_code == 200 and "Сохранено" in ok.text

    response = client.post(
        f"/channels/{ch.id}/card", data=card_form(purpose="я" * (CHANNEL_PURPOSE_MAX + 1))
    )

    assert response.status_code == 400
    assert "Цель не длиннее" in response.text and "Сохранено" not in response.text
    db.refresh(ch)
    assert ch.purpose == "я" * 200  # the card keeps its own cut; the 400 request changed nothing


def test_channel_page_shows_card_form(client, db):
    ch = card_setup(db)

    html = client.get(f"/channels/{ch.id}").text

    assert f'hx-post="/channels/{ch.id}/card"' in html
    assert '<option value="Новости" selected>' in html
    assert '<option value="Реалисты"' in html and 'value="old"' in html


def test_channel_page_shows_side_code_select(client, db):
    ch = card_setup(db)

    html = client.get(f"/channels/{ch.id}").text
    assert 'name="side_code"' in html and "не задана" in html
    assert '<option value="Запад">' in html and "selected>Запад" not in html

    ch.side_code = "Восток"
    db.commit()
    html = client.get(f"/channels/{ch.id}").text
    assert '<option value="Восток" selected>' in html

    ch.side_code = "Снятая"  # no longer in settings: stays visible, marked
    db.commit()
    html = client.get(f"/channels/{ch.id}").text
    assert '<option value="Снятая" selected>Снятая (нет в настройках)</option>' in html


def test_card_save_stores_values_and_answers_with_card(client, db):
    ch = card_setup(db)

    response = client.post(f"/channels/{ch.id}/card", data=card_form())

    assert response.status_code == 200
    assert "Сохранено" in response.text and 'id="channel-card"' in response.text
    db.refresh(ch)
    assert (ch.role_main, ch.role_extra, ch.purpose, ch.side, ch.school, ch.side_code) == (
        "Аналитик",
        "Новости",
        "цель",
        "запад",
        "Реалисты",
        "Запад",
    )


def test_card_save_empty_fields_become_null(client, db):
    ch = card_setup(db)
    ch.side = "x"
    ch.side_code = "Запад"
    db.commit()

    response = client.post(
        f"/channels/{ch.id}/card",
        data=card_form(role_main="", role_extra="", purpose="", side="", school="", side_code=""),
    )

    assert response.status_code == 200
    db.refresh(ch)
    assert (ch.role_main, ch.role_extra, ch.purpose, ch.side, ch.school, ch.side_code) == (
        None,
    ) * 6


@pytest.mark.parametrize(
    ("field", "text"),
    [
        ("role_main", "Основной роли нет в настройках"),
        ("role_extra", "Дополнительной роли нет в настройках"),
        ("school", "Такой школы нет в настройках"),
        ("side_code", "Такой стороны нет в настройках."),
    ],
)
def test_card_save_unknown_value_is_400_and_changes_nothing(client, db, field, text):
    ch = card_setup(db)

    response = client.post(f"/channels/{ch.id}/card", data=card_form(**{field: "Чужая"}))

    assert response.status_code == 400
    assert text in response.text and "Сохранено" not in response.text
    assert 'value=" цель "' in response.text  # the typed values stay in the form
    db.refresh(ch)
    assert (ch.role_main, ch.role_extra, ch.purpose, ch.side, ch.school, ch.side_code) == (
        "Новости",
        None,
        "old",
        None,
        None,
        None,
    )


def test_card_save_unknown_channel_is_404(client):
    assert client.post("/channels/9999/card", data=card_form()).status_code == 404


@pytest.mark.parametrize("page", ["0", "-1", "10001", str(10**20)])
def test_feed_page_out_of_range_is_422(client, db, page):
    ch = make_channel(db)
    assert client.get(f"/channels/{ch.id}", params={"page": page}).status_code == 422
    assert client.get(f"/channels/{ch.id}/posts", params={"page": page}).status_code == 422


# --- topics come from settings.topics ---

NEW_TOPIC = {"code": "ai_tech", "title": "ИИ и технологии", "hint": "модели, чипы"}


def test_new_topic_from_settings_is_a_filter_option_and_filter(client, db):
    from core.topics import DEFAULT_TOPICS

    set_setting(db, "topics", [*DEFAULT_TOPICS, NEW_TOPIC])
    ch = make_channel(db)
    add_extraction(db, make_post(db, ch, 1, "post A"), ["ai_tech"])
    add_extraction(db, make_post(db, ch, 2, "post B"), ["politics"])

    html = feed_posts(client, ch, topic="ai_tech")

    assert '<option value="ai_tech"' in html and "ИИ и технологии" in html
    assert shown(html) == "A"


def test_topic_removed_from_settings_is_ignored_in_filter(client, db):
    set_setting(db, "topics", [NEW_TOPIC])
    ch = make_channel(db)
    make_post(db, ch, 1, "post A")
    db.commit()

    html = feed_posts(client, ch, topic="politics")

    assert shown(html) == "A" and '<option value="politics"' not in html


def test_review_shows_titles_from_settings_and_code_for_unknown(client, db):
    set_setting(db, "topics", [NEW_TOPIC])
    ch = make_review(db, suggestion={**SUGGESTION, "topics": ["ai_tech", "old_code"]})

    html = client.get(f"/channels/{ch.id}").text

    assert "ИИ и технологии, old_code" in html


# --- consistency of forecasts ---


def consistent_block(html: str) -> str:
    start = html.index('id="channel-consistency"')
    return html[start : html.index("</aside>", start)]


def test_channel_page_consistency_empty_without_questions(client, db):
    ch = make_channel(db, 1)
    make_post(db, ch, 1)
    block = consistent_block(client.get(f"/channels/{ch.id}").text)
    assert "Связность прогнозов" in block and "Противоречий не найдено" in block
    assert "/questions/" not in block


def test_channel_page_consistency_lists_contradictions_with_links(client, db):
    from core.questions.graph import add_edge, confirm_edge
    from core.questions.store import create_question, link_forecast

    ch = make_channel(db, 1)
    questions = [
        create_question(db, "Нефть выше 100 <b>долларов</b>"),
        create_question(db, "Нефть ниже 60"),
    ]
    confirm_edge(db, add_edge(db, questions[0].id, questions[1].id, "excludes"))
    for n, (question, probability) in enumerate(zip(questions, (0.7, 0.6), strict=True), start=1):
        post = make_post(db, ch, n)
        snapshot = db.get(PromptSnapshot, "web-snap") or PromptSnapshot(hash="web-snap", text="p")
        db.add(snapshot)
        db.flush()
        extraction = Extraction(
            post_id=post.id, snapshot_hash="web-snap", model="m", data={}, is_current=True
        )
        db.add(extraction)
        db.flush()
        forecast = Forecast(
            post_id=post.id,
            extraction_id=extraction.id,
            claim_local_id="c1",
            text="прогноз",
            probability=probability,
        )
        db.add(forecast)
        db.flush()
        link_forecast(db, forecast, question, "same")
    db.commit()

    block = consistent_block(client.get(f"/channels/{ch.id}").text)

    assert "Противоречий не найдено" not in block
    assert f'href="/questions/{questions[0].id}"' in block
    assert f'href="/questions/{questions[1].id}"' in block
    assert "&lt;b&gt;долларов&lt;/b&gt;" in block  # question text is escaped
    assert "70% + 60% = 130%" in block


# --- calibration and skill on the channel page ---


def test_channel_page_shows_calibration_table_and_skill(client, db):
    channel = calibrated_channel(db, 7001, [(4, None, 0.7, "yes")] * 5 + [(4, None, 0.7, "no")] * 5)
    db.commit()
    html = client.get(f"/channels/{channel.id}").text
    assert "<h3>Калибровка</h3>" in html
    assert "<td>уровень 4</td>" in html
    assert "<td>без оговорок</td>" in html
    assert "<dt>Навык</dt>" in html


def test_channel_page_calibration_empty_message(client, db):
    channel = Channel(tg_id=7002, username="calib_empty", status="active")
    db.add(channel)
    db.commit()
    html = client.get(f"/channels/{channel.id}").text
    assert "Нет уровня, где закрыто хотя бы 5 прогнозов." in html


# --- "Насколько верить": trust shares under the rating ---


def trust_block(html: str) -> str:
    return html.split('id="channel-trust"')[1].split("</div>")[0]


def test_channel_page_trust_shares_with_counts(client, db):
    channel = make_channel(db, 7101)
    now = datetime.now(UTC)
    posts = [
        make_post(
            db,
            channel,
            i + 1,
            date=now - timedelta(days=1),
            fwd_from_chat_id=777 if i < 3 else None,
        )
        for i in range(12)
    ]
    make_post(db, channel, 99, date=now - timedelta(days=40), fwd_from_chat_id=777)  # out of window
    claims = (
        [trust_claim(origin="own")] * 10
        + [trust_claim(origin="named_source")] * 5
        + [trust_claim(origin="anonymous_source")] * 2
        + [trust_claim(origin="rumor")]
        + [trust_claim(origin=None)] * 2
        + [trust_claim(quote_ok=False)] * 4
    )
    for i, post in enumerate(posts):
        trust_extraction(db, post, claims[2 * i : 2 * i + 2])
    db.commit()

    html = client.get(f"/channels/{channel.id}").text
    block = trust_block(html)
    assert "<h2>Насколько верить</h2>" in html
    assert "Посты и утверждения за 30 дней" in block
    assert "мало данных</span>" not in block
    assert "<dt>Репосты</dt><dd>25% · 3 из 12</dd>" in block
    assert "<dt>Цитата не найдена</dt><dd>17% · 4 из 24</dd>" in block
    assert "(n = 20)" in block
    assert "<dt>автор</dt><dd>50%</dd>" in block
    assert "<dt>названный источник</dt><dd>25%</dd>" in block
    assert "<dt>анонимный источник</dt><dd>10%</dd>" in block
    assert "<dt>слух</dt><dd>5%</dd>" in block
    assert "<dt>не указан</dt><dd>10%</dd>" in block


def test_channel_page_trust_few_data_shows_counts_only(client, db):
    channel = make_channel(db, 7102)
    now = datetime.now(UTC)
    first = make_post(db, channel, 1, date=now - timedelta(days=2), fwd_from_chat_id=777)
    make_post(db, channel, 2, date=now - timedelta(days=2))
    trust_extraction(db, first, [trust_claim(origin="own"), trust_claim(quote_ok=None)])
    db.commit()

    html = client.get(f"/channels/{channel.id}").text
    block = trust_block(html)
    assert "мало данных</span>" in block
    assert "<dt>Репосты</dt><dd>1 из 2</dd>" in block
    assert "<dt>Цитата не найдена</dt><dd>1 из 2</dd>" in block
    assert "(n = 1)" in block
    assert "<dt>автор</dt>" not in block and "%" not in block
    # the rating block above keeps its own texts
    assert "<h3>Рейтинг точности</h3>" in html and "Исходов пока нет." in html


# --- the "Позиции" tab ---


def positions_story(db: Session):
    """A channel with one story: support, then oppose on its thesis (a stance change)."""
    channel = pos_channel(db)
    story = pos_story(db, "web-pos-change", "Нефтяной сюжет")
    thesis = pos_thesis(db, story, "Цены вырастут")
    first, second = pos_digest(db, POS_NOW - timedelta(days=1)), pos_digest(db, POS_NOW)
    p1, p2 = pos_post(db, channel), pos_post(db, channel, url="https://t.me/x/77")
    second.content = {"stories": [pos_entry(story, channel, [p2], "Канал ждёт падения цен")]}
    db.flush()
    pos_claim(db, thesis, p1, "support", first)
    pos_claim(db, thesis, p2, "oppose", second)
    pos_link(db, story, p1, first)
    pos_link(db, story, p2, second)
    return channel, story, p2


def test_positions_tab_shows_position_and_change_badge(client, db):
    channel, story, post = positions_story(db)
    set_setting(db, "theses_enabled", True)
    db.commit()

    html = client.get(f"/channels/{channel.id}").text

    assert 'href="#positions"' in html and 'id="channel-positions"' in html
    assert f'<a href="/stories/{story.id}">Нефтяной сюжет</a>' in html
    assert "Канал ждёт падения цен" in html and "02.11.2026 12:00" in html  # Tbilisi time
    assert (
        f'<a href="https://t.me/x/77" target="_blank" rel="noopener">пост {post.tg_msg_id}</a>'
        in html
    )
    assert "позиция изменилась" in html and "Цены вырастут" in html
    assert "прежде: поддерживал, 01.11.2026 12:00" in html
    assert "Тезисы выключены" not in html


def test_positions_fragment_filters_by_topic(client, db):
    channel = pos_channel(db)
    war, money = pos_story(db, "web-pos-war", "Сюжет-В"), pos_story(db, "web-pos-money", "Сюжет-Д")
    digest = pos_digest(db, POS_NOW)
    pos_link(db, war, pos_post(db, channel, topics=("war_security",)), digest)
    pos_link(db, money, pos_post(db, channel, topics=("money_markets",)), digest)
    db.commit()

    html = client.get(f"/channels/{channel.id}/positions", params={"topic": "war_security"}).text

    assert html.lstrip().startswith('<div id="channel-positions">')
    assert "Сюжет-В" in html and "Сюжет-Д" not in html
    assert '<option value="war_security" selected>' in html
    assert "<td>—</td>" in html  # an old digest: no position text, no posts

    html = client.get(f"/channels/{channel.id}/positions", params={"topic": "no_such"}).text
    assert "Сюжет-В" in html and "Сюжет-Д" in html


def test_positions_hint_when_theses_off_and_empty_state(client, db):
    channel = make_channel(db, 1)
    set_setting(db, "theses_enabled", False)
    db.commit()

    html = client.get(f"/channels/{channel.id}").text

    assert "Тезисы выключены — включите шаг «Тезисы» в «Расходы и настройки»" in html
    assert "Канал пока не занимал позиций в сюжетах" in html


@pytest.mark.parametrize("page", ["0", str(10**20)])
def test_positions_bad_page_is_422(client, db, page):
    channel = make_channel(db, 1)
    assert client.get(f"/channels/{channel.id}/positions", params={"page": page}).status_code == 422


def test_positions_unknown_channel_is_404(client):
    assert client.get("/channels/999999/positions").status_code == 404


# --- the "Взгляд автора" tab ---

VIEW_AT = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)


@pytest.fixture
def view_ready(db):
    """An active `channel_view` prompt and the snapshot of the extractions."""
    db.execute(update(Prompt).where(Prompt.kind == "channel_view").values(is_active=False))
    db.add(Prompt(kind="channel_view", version=9001, text="ПРОМПТ ВЗГЛЯДА JSON", is_active=True))
    if db.get(PromptSnapshot, "profile-web") is None:
        db.add(PromptSnapshot(hash="profile-web", text="p"))
    db.commit()
    return db


def recent_post(db: Session, channel: Channel, n: int) -> Post:
    """A `done` post of the last hours with a current extraction (input of the view)."""
    post = make_post(db, channel, n, status="done", date=datetime.now(UTC) - timedelta(hours=n))
    db.add(
        Extraction(
            post_id=post.id,
            snapshot_hash="profile-web",
            model="fake",
            data={"post_id": post.id, "summary": f"итог {n}"},
            is_current=True,
        )
    )
    db.commit()
    return post


def add_view(db: Session, channel: Channel, created_at=VIEW_AT, **content) -> ChannelView:
    if db.get(PromptSnapshot, "profile-web") is None:
        db.add(PromptSnapshot(hash="profile-web", text="p"))
    row = ChannelView(
        channel_id=channel.id,
        period_from=created_at - timedelta(days=7),
        period_to=created_at,
        content={"summary": "Итог", "theses": [], "forecasts": [], "tone": "", "left_posts": 0}
        | content,
        model="view-model",
        snapshot_hash="profile-web",
        cost_usd=0.0123,
        created_at=created_at,
    )
    db.add(row)
    db.commit()
    return row


def view_rows(db: Session, channel: Channel) -> list[ChannelView]:
    return list(db.scalars(select(ChannelView).where(ChannelView.channel_id == channel.id)))


def view_answer(post: Post) -> dict:
    return {
        "summary": "Канал ждёт эскалации",
        "theses": [{"text": "Эскалация близко", "post_ids": [post.id], "status": "new"}],
        "forecasts": [{"text": "Будет удар", "post_ids": [post.id]}],
        "tone": "тревожный",
    }


def view_block(html: str) -> str:
    return html[html.index('id="channel-view"') :]


def test_view_tab_shows_latest_view_with_badges_links_and_history(client, db):
    channel = make_channel(db, 1)
    other = make_channel(db, 2)
    post = make_post(db, channel, 5)
    foreign = make_post(db, other, 6)
    ids = [post.id, foreign.id, 999999999]
    add_view(db, channel, VIEW_AT - timedelta(days=7), summary="Прошлый итог недели")
    add_view(
        db,
        channel,
        summary="Свежий итог недели",
        theses=[
            {"text": "Тезис-Н", "post_ids": ids, "status": "new", "prev_text": None},
            {"text": "Тезис-Б", "post_ids": [post.id], "status": "same", "prev_text": "Тезис-Б"},
            {"text": "Тезис-И", "post_ids": [post.id], "status": "changed", "prev_text": "Старое"},
            {"text": "Тезис-С", "post_ids": [], "status": "dropped", "prev_text": "Тезис-С"},
        ],
        forecasts=[{"text": "Прогноз-П", "post_ids": [post.id]}],
        tone="Сдержанный тон",
        left_posts=3,
    )

    html = client.get(f"/channels/{channel.id}").text

    assert 'href="#view"' in html
    block = view_block(html)
    assert "Срез от 02.11.2026 12:00" in block  # Tbilisi time
    assert "Период: 26.10.2026 12:00 — 02.11.2026 12:00" in block
    assert "модель view-model" in block and "$0.0123" in block
    assert "Не вошло постов: 3" in block
    for label in ("новый", "без изменений", "изменился", "снят"):
        assert f">{label}</span>" in block
    assert 'Тезис-И <span class="meta">было: Старое</span>' in block
    assert "было: Тезис-Б" not in block
    assert "Прогноз-П" in block and "Тон: Сдержанный тон" in block
    link = f'<a href="{post.url}" target="_blank" rel="noopener">пост {post.tg_msg_id}</a>'
    assert link in block
    assert foreign.url not in block and "999999999" not in block
    assert block.index("Свежий итог недели") < block.index("Прошлые срезы")
    assert block.index("Прошлые срезы") < block.index("Прошлый итог недели")
    assert "Срезов пока нет" not in block


def test_view_tab_empty_state_and_paid_button(client, db):
    channel = make_channel(db, 1)

    block = view_block(client.get(f"/channels/{channel.id}").text)

    assert "Срезов пока нет" in block and "Прошлые срезы" not in block
    assert f'hx-post="/channels/{channel.id}/view/rebuild"' in block
    assert 'class="paid"' in block and "hx-confirm=" in block and "≈ $" in block


def test_view_history_pages_by_twenty(client, db):
    channel = make_channel(db, 1)
    for n in range(22):
        add_view(db, channel, VIEW_AT - timedelta(days=n), summary=f"Срез-{n:02d}")

    block = view_block(client.get(f"/channels/{channel.id}").text)
    assert "Срез-00" in block and "Срез-20" in block and "Срез-21" not in block
    assert f'href="/channels/{channel.id}/view?page=2"' in block

    html = client.get(f"/channels/{channel.id}/view", params={"page": 2}).text
    assert html.lstrip().startswith('<div id="channel-view">')
    assert "Срез-00" in html  # the latest view stays on top
    assert "Срез-21" in html and "Срез-20" not in html
    assert f'href="/channels/{channel.id}/view?page=1"' in html


def test_view_shows_last_failed_step_attempt_until_a_newer_view(client, db):
    channel = make_channel(db, 1)
    add_view(db, channel, VIEW_AT - timedelta(days=7))
    entry = {"count": 1, "last_at": VIEW_AT.isoformat(), "error": "Пустой summary"}
    record = {"slot": VIEW_AT.isoformat(), "channels": {str(channel.id): entry}}
    set_setting(db, VIEW_ATTEMPTS_KEY, record)
    db.commit()

    html = client.get(f"/channels/{channel.id}/view").text
    assert "Последняя попытка шага не удалась (02.11.2026 12:00): Пустой summary" in html

    add_view(db, channel, VIEW_AT + timedelta(hours=1))
    assert "Пустой summary" not in client.get(f"/channels/{channel.id}/view").text


def test_view_rebuild_adds_a_row_and_keeps_attempts(client, view_ready):
    channel = make_channel(view_ready, 1)
    post = recent_post(view_ready, channel, 1)
    add_view(view_ready, channel, VIEW_AT, summary="Старый срез")
    record = {"slot": VIEW_AT.isoformat(), "channels": {}}
    set_setting(view_ready, VIEW_ATTEMPTS_KEY, record)
    view_ready.commit()
    llm = FakeLLM(view_answer(post))
    use_llm(llm)

    response = client.post(f"/channels/{channel.id}/view/rebuild")

    assert response.status_code == 200
    assert response.text.lstrip().startswith('<div id="channel-view">')
    assert "Срез обновлён." in response.text and "Канал ждёт эскалации" in response.text
    assert f'href="{post.url}"' in response.text
    assert len(llm.calls) == 1
    assert llm.calls[0]["purpose"] == "channel_view" and llm.calls[0]["priority"] == "daily"
    assert len(view_rows(view_ready, channel)) == 2
    assert get_setting(view_ready, VIEW_ATTEMPTS_KEY) == record


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (BudgetExceeded("limit"), "Месячный лимит расходов на LLM исчерпан."),
        (PeakHoursDeferred("peak"), "часы пик"),
        (LLMRejected("rejected"), "Ошибка обращения к LLM: rejected"),
        (LLMError("boom"), "Ошибка обращения к LLM: boom"),
    ],
)
def test_view_rebuild_gateway_errors_are_400_and_save_nothing(client, view_ready, error, text):
    channel = make_channel(view_ready, 1)
    recent_post(view_ready, channel, 1)
    add_view(view_ready, channel, summary="Старый срез")
    snapshots = view_ready.scalar(select(func.count()).select_from(PromptSnapshot))
    use_llm(FakeLLM(error))

    response = client.post(f"/channels/{channel.id}/view/rebuild")

    assert response.status_code == 400
    assert '<p class="status fail">' in response.text and text in response.text
    assert [r.content["summary"] for r in view_rows(view_ready, channel)] == ["Старый срез"]
    assert view_ready.scalar(select(func.count()).select_from(PromptSnapshot)) == snapshots


def test_view_rebuild_bad_answer_twice_is_400(client, view_ready):
    channel = make_channel(view_ready, 1)
    recent_post(view_ready, channel, 1)
    llm = FakeLLM({"summary": ""}, LLMBadResponse("не JSON"))
    use_llm(llm)

    response = client.post(f"/channels/{channel.id}/view/rebuild")

    assert response.status_code == 400 and "неверно дважды подряд" in response.text
    assert len(llm.calls) == 2 and view_rows(view_ready, channel) == []


def test_view_rebuild_without_input_posts_is_400_without_call(client, view_ready):
    channel = make_channel(view_ready, 1)
    make_post(view_ready, channel, 1, status="done")  # old and without an extraction
    llm = FakeLLM()
    use_llm(llm)

    response = client.post(f"/channels/{channel.id}/view/rebuild")

    assert response.status_code == 400
    assert "За 7 дней нет разобранных постов — срез не построен." in response.text
    assert llm.calls == [] and view_rows(view_ready, channel) == []


def test_view_rebuild_with_foreign_origin_is_rejected(client, view_ready):
    channel = make_channel(view_ready, 1)
    recent_post(view_ready, channel, 1)
    llm = FakeLLM()
    use_llm(llm)

    response = client.post(
        f"/channels/{channel.id}/view/rebuild", headers={"Origin": "http://evil.example"}
    )

    assert response.status_code == 403 and llm.calls == []


def test_view_unknown_channel_is_404_and_bad_page_is_422(client, db):
    use_llm(FakeLLM())
    assert client.post("/channels/999999/view/rebuild").status_code == 404
    assert client.get("/channels/999999/view").status_code == 404
    channel = make_channel(db, 1)
    assert client.get(f"/channels/{channel.id}/view", params={"page": 0}).status_code == 422
