"""UI foundation: sidebar groups, status tones, every menu page renders."""

from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from core.db.models import (
    CHANNEL_STATUSES,
    CHANNEL_SUBSCRIPTIONS,
    DRAFT_STATUSES,
    METRIC_RUN_STATUSES,
    METRIC_STATUSES,
    POST_STATUSES,
    QUESTION_EDGE_STATUSES,
    TG_ACCOUNT_STATUSES,
    Channel,
    Digest,
    Draft,
    LlmUsage,
)
from core.db.settings import set_setting
from core.forecasts import FORECAST_STATUSES, local_today
from core.llm_gateway import registry as reg
from core.questions.graph import add_edge
from core.questions.store import create_question
from tests.test_forecasts import add_forecast, make_channel, make_extraction
from tests.test_questions_stats import position
from tests.test_web_channels import add_extraction as channels_extraction
from tests.test_web_channels import make_channel as channels_make
from tests.test_web_channels import make_post as channels_post
from tests.test_web_channels import make_review
from tests.test_web_dev import SETTINGS
from tests.test_web_dev import make_account as dev_account
from tests.test_web_dev import make_bot as dev_bot
from tests.test_web_dev import make_notify as dev_notify
from tests.test_web_digests import make_channel as digest_channel
from tests.test_web_digests import make_digest as digest_make
from tests.test_web_digests import make_post as digest_post
from tests.test_web_digests import story as digest_story
from tests.test_web_drafts import make_draft as drafts_make
from tests.test_web_forecasts import seed as forecasts_seed
from tests.test_web_gold import make_item as gold_make
from tests.test_web_metrics import make_metric as metrics_make
from tests.test_web_prompts import make_version as prompts_make
from tests.test_web_stories import link as stories_link
from tests.test_web_stories import make_story as stories_make
from web.app import app
from web.deps import get_app_settings, get_session
from web.templating import (
    MENU,
    MENU_GROUPS,
    STATUS_TONES,
    SUBSCRIPTION_LABELS,
    SUBSCRIPTION_TONES,
    budget_banner,
    budget_meter,
    nav_counts,
    status_tone,
    subscription_tone,
    templates,
)

TONES = {"ok", "warn", "fail", "info", "accent", "muted"}


@pytest.fixture
def client(db: Session, monkeypatch) -> Iterator[TestClient]:
    monkeypatch.setattr("web.templating.session_factory", lambda: nullcontext(db))
    app.dependency_overrides[get_session] = lambda: db
    app.dependency_overrides[get_app_settings] = lambda: SETTINGS
    yield TestClient(app, follow_redirects=False)
    app.dependency_overrides.clear()


def test_every_menu_path_is_in_exactly_one_group():
    grouped = [path for _, paths in MENU_GROUPS for path in paths]
    menu_paths = [path for path, _ in MENU]
    assert sorted(grouped) == sorted(menu_paths)
    assert len(grouped) == len(set(grouped))


def test_menu_groups_global_has_titles_from_menu():
    titles = dict(MENU)
    groups = templates.env.globals["menu_groups"]
    assert [name for name, _ in groups] == [name for name, _ in MENU_GROUPS]
    for (_, paths), (_, items) in zip(MENU_GROUPS, groups, strict=True):
        assert items == [(path, titles[path]) for path in paths]


def test_every_status_has_a_tone():
    statuses = {
        *CHANNEL_STATUSES,
        *DRAFT_STATUSES,
        *METRIC_STATUSES,
        *METRIC_RUN_STATUSES,
        *TG_ACCOUNT_STATUSES,
        *POST_STATUSES,
        *FORECAST_STATUSES,
        *QUESTION_EDGE_STATUSES,
    }
    assert statuses <= set(STATUS_TONES)
    for status in statuses:
        assert status_tone(status) == STATUS_TONES[status]
    assert set(STATUS_TONES.values()) <= TONES


def test_status_tone_values_from_the_plan():
    assert status_tone("review") == "warn"
    assert status_tone("approved") == "accent"
    assert status_tone("error") == "fail"
    assert status_tone("authorized") == "ok"


def test_unknown_status_is_muted():
    assert status_tone("no-such-status") == "muted"
    assert status_tone("") == "muted"


def test_status_tone_is_a_template_global():
    assert templates.env.globals["status_tone"] is status_tone


def test_every_subscription_state_has_a_tone_and_label():
    assert set(SUBSCRIPTION_TONES) == set(CHANNEL_SUBSCRIPTIONS) == set(SUBSCRIPTION_LABELS)
    assert set(SUBSCRIPTION_TONES.values()) <= TONES
    assert subscription_tone("error") == "fail" and subscription_tone("joined") == "ok"
    assert subscription_tone("no-such-state") == "muted"
    assert templates.env.globals["subscription_tone"] is subscription_tone


@pytest.mark.parametrize("path", [path for path, _ in MENU])
def test_menu_page_renders(client: TestClient, path: str):
    response = client.get(path)
    assert response.status_code == 200
    assert 'class="sidebar"' in response.text
    assert "page-header" in response.text
    assert response.text.count("<h1") == 1


def render(source: str, **context) -> str:
    return templates.env.from_string('{% import "_ui.html" as ui %}' + source).render(**context)


def test_page_header_has_h1_crumbs_and_caller():
    html = render(
        '{% call ui.page_header("Каналы", "всего 3", [("Сводка", "/"), ("Каналы", "/channels")]) %}'
        "<button>Добавить</button>{% endcall %}"
    )
    assert html.count("<h1>") == 1
    assert "<h1>Каналы</h1>" in html
    assert 'class="page-header"' in html
    assert '<a href="/">Сводка</a>' in html
    assert '<a href="/channels">Каналы</a>' in html
    assert '<p class="page-sub">всего 3</p>' in html
    assert '<div class="actions"><button>Добавить</button></div>' in html


def test_page_header_minimal_has_no_optional_blocks():
    html = render('{{ ui.page_header("Сводка") }}')
    assert "<h1>Сводка</h1>" in html
    assert "crumbs" not in html
    assert "page-sub" not in html
    assert "actions" not in html


def test_page_header_escapes_title():
    assert "&lt;b&gt;" in render("{{ ui.page_header(t) }}", t="<b>")


def test_badge_tone_and_default():
    assert 'class="badge tone-ok"' in render('{{ ui.badge("ok", "ok") }}')
    assert 'class="badge tone-muted"' in render('{{ ui.badge("x") }}')


def test_status_badge_uses_tone_and_label():
    html = render('{{ ui.status_badge("review") }}')
    assert "tone-warn" in html
    assert "ждёт решения" in html


def test_status_badge_explicit_label_and_unknown_status():
    html = render('{{ ui.status_badge("draft", "черновик") }}')
    assert "tone-muted" in html
    assert ">черновик<" in html
    assert "tone-muted" in render('{{ ui.status_badge("zzz") }}')


def test_stat_with_and_without_hint():
    html = render('{{ ui.stat("Сюжетов", 5, "за период") }}')
    assert 'class="stat-label">Сюжетов<' in html
    assert 'class="stat-value">5<' in html
    assert 'class="stat-hint">за период<' in html
    assert "stat-hint" not in render('{{ ui.stat("A", 1) }}')


def test_empty_text_and_caller():
    html = render('{% call ui.empty("Пока пусто") %}<a href="/x">Создать</a>{% endcall %}')
    assert 'class="empty"' in html
    assert "Пока пусто" in html
    assert '<a href="/x">Создать</a>' in html
    plain = render('{{ ui.empty("Пока пусто") }}')
    assert "Пока пусто" in plain
    assert "<a" not in plain


def test_tabs_mark_current_and_show_count():
    items = [("due", "К проверке", "/forecasts?tab=due", 3), ("all", "Все", "/forecasts", None)]
    html = render("{{ ui.tabs(items, 'due') }}", items=items)
    assert html.count("tab current") == 1
    assert 'class="tab current"' in html
    assert 'href="/forecasts?tab=due"' in html
    assert 'class="badge tone-muted">3<' in html
    assert 'class="tab">Все</a>' in html.replace(" </a>", "</a>")


def test_tabs_zero_count_is_shown():
    html = render("{{ ui.tabs(items, 'a') }}", items=[("a", "A", "#a", 0)])
    assert ">0<" in html


def test_money_uses_usd():
    assert render("{{ ui.money(0.5) }}") == "$0.5000"
    assert render("{{ ui.money(12.5) }}") == "$12.50"
    assert render("{{ ui.money(none) }}", none=None) == "—"


def test_steps_mark_done_and_current():
    items = [("draft", "Черновик"), ("approved", "Одобрен"), ("published", "Опубликован")]
    html = render("{{ ui.steps(items, 'approved') }}", items=items)
    assert '<ol class="steps">' in html
    assert '<li class="done">Черновик</li>' in html
    assert 'class="current"' in html and ">Одобрен</li>" in html
    assert "<li>Опубликован</li>" in html
    assert html.count('class="current"') == 1


def test_ui_template_has_no_inline_styles():
    from pathlib import Path

    source = (Path(templates.env.loader.searchpath[0]) / "_ui.html").read_text(encoding="utf-8")
    assert 'style="' not in source


def test_no_template_has_inline_styles():
    from pathlib import Path

    folder = Path(templates.env.loader.searchpath[0])
    files = sorted(folder.glob("*.html"))
    assert files
    offenders = [f.name for f in files if 'style="' in f.read_text(encoding="utf-8")]
    assert offenders == []


def test_only_ui_template_has_h1():
    from pathlib import Path

    folder = Path(templates.env.loader.searchpath[0])
    files = [f for f in sorted(folder.glob("*.html")) if f.name != "_ui.html"]
    assert files
    offenders = [f.name for f in files if "<h1" in f.read_text(encoding="utf-8")]
    assert offenders == []


def _template_files():
    from pathlib import Path

    folder = Path(templates.env.loader.searchpath[0])
    files = [f for f in sorted(folder.glob("*.html")) if f.name != "_ui.html"]
    assert files
    return files


def test_every_table_is_inside_a_table_wrap():
    offenders = []
    for f in _template_files():
        text = f.read_text(encoding="utf-8")
        if text.count("<table") > text.count('class="table-wrap"'):
            offenders.append(f.name)
    assert offenders == []


def test_no_back_arrow_links_except_pager():
    # "← новее / ← назад" are pagers and stay; "← <section>" as a way back is replaced by crumbs.
    pager = ("← новее", "← Новее", "← назад")
    offenders = []
    for f in _template_files():
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if "← " in line and not any(p in line for p in pager):
                offenders.append(f"{f.name}:{n}")
    assert offenders == []


# --- app.js ---


def test_app_js_is_served_and_has_chart_helper(client):
    response = client.get("/static/app.js")
    assert response.status_code == 200
    assert "window.gaChart" in response.text
    assert "data-copy" in response.text
    assert "fetch(" not in response.text and "XMLHttpRequest" not in response.text


def test_pages_link_app_js_with_defer(client):
    html = client.get("/").text
    assert '<script src="/static/app.js" defer></script>' in html


# --- nav_counts / budget_meter / budget_banner(meter) ---


def broken_factory():
    raise RuntimeError("db is down")


def test_globals_survive_a_broken_database(monkeypatch):
    monkeypatch.setattr("web.templating.session_factory", broken_factory)
    assert nav_counts() == {}
    assert budget_meter() == {}
    assert budget_banner() is None
    assert budget_banner(budget_meter()) is None


def test_nav_counts_are_template_globals():
    assert templates.env.globals["nav_counts"] is nav_counts
    assert templates.env.globals["budget_meter"] is budget_meter


def test_nav_counts_on_empty_database(client):
    assert nav_counts() == {"/channels": 0, "/forecasts": 0, "/drafts": 0}


def test_nav_counts_match_data(client, db):
    today = local_today()
    db.add_all(
        [
            Channel(tg_id=901, username="rev1", status="review"),
            Channel(tg_id=902, username="rev2", status="review"),
            Channel(tg_id=903, username="act", status="active"),
        ]
    )
    channel = make_channel(db, 904, "fc")
    post, extraction = make_extraction(db, channel, 1)
    add_forecast(db, post, extraction, "a", deadline=today - timedelta(days=3))
    add_forecast(db, post, extraction, "b", deadline=today + timedelta(days=30))
    add_forecast(db, post, extraction, "c", deadline=today - timedelta(days=9), outcome="yes")
    digest = Digest(
        period_from=datetime(2026, 6, 1, tzinfo=UTC),
        period_to=datetime(2026, 6, 2, tzinfo=UTC),
        content={"stories": []},
    )
    db.add(digest)
    db.flush()
    for i, status in enumerate(("draft", "approved", "publishing", "published")):
        db.add(Draft(digest_id=digest.id, story_key=f"s{i}", text="t", status=status))
    db.flush()
    assert nav_counts() == {"/channels": 2, "/forecasts": 1, "/drafts": 3}


def add_usage(db, cost, ts=None):
    db.add(
        LlmUsage(
            ts=ts or datetime.now(UTC),
            purpose="extraction",
            priority="daily",
            model="m",
            cost_usd=cost,
        )
    )
    db.flush()


def test_budget_meter_share_from_spent(client, db):
    set_setting(db, "monthly_limit_usd", 20)
    add_usage(db, 5.0)
    add_usage(db, 3.0)
    add_usage(db, 100.0, ts=datetime.now(UTC) - timedelta(days=70))  # another month
    meter = budget_meter()
    assert meter["spent"] == pytest.approx(8.0)
    assert meter["limit"] == 20.0
    assert meter["share"] == pytest.approx(0.4)


def test_budget_meter_share_can_exceed_one_and_zero_limit_is_full(client, db):
    set_setting(db, "monthly_limit_usd", 4)
    add_usage(db, 5.0)
    assert budget_meter()["share"] == pytest.approx(1.25)
    set_setting(db, "monthly_limit_usd", 0)
    assert budget_meter()["share"] == 1.0


def test_budget_banner_from_meter_does_not_touch_the_database(monkeypatch):
    monkeypatch.setattr("web.templating.session_factory", broken_factory)
    text = budget_banner({"spent": 20.0, "limit": 20.0, "share": 1.0})
    assert text is not None and "Лимит исчерпан" in text
    assert "$20.00" in text
    assert budget_banner({"spent": 5.0, "limit": 20.0, "share": 0.25}) is None


def test_budget_banner_without_argument_still_reads_the_database(client, db):
    set_setting(db, "monthly_limit_usd", 4)
    assert budget_banner() is None
    add_usage(db, 5.0)
    assert "Лимит исчерпан" in budget_banner()


# --- full smoke test: every page with minimal data (GET only, no LLM, no Telegram) ---


def assert_page(response) -> None:
    assert response.status_code == 200, response.text[:300]
    assert 'class="sidebar"' in response.text
    assert "page-header" in response.text
    assert response.text.count("<h1") == 1


def seeded_digest(db: Session):
    channel = digest_channel(db, 31)
    post = digest_post(db, channel, 11)
    return digest_make(
        db,
        [
            digest_story(
                "oil",
                [{"channel_id": channel.id, "post_ids": [post.id], "text": "Нефть дорожает"}],
            )
        ],
    )


@pytest.mark.parametrize("status", ["active", "new", "backfill", "paused"])
def test_channel_page_renders(client, db, status):
    channel = channels_make(db, 21, status=status)
    for n in (1, 2):
        post = channels_post(db, channel, n, "нефть")
        channels_extraction(db, post, ["politics"], forecast=n == 1)
    assert_page(client.get(f"/channels/{channel.id}"))


def test_channel_page_without_posts_renders(client, db):
    channel = channels_make(db, 22)
    assert_page(client.get(f"/channels/{channel.id}"))


def test_channel_review_page_renders(client, db):
    channel = make_review(db)
    assert channel.status == "review"
    assert_page(client.get(f"/channels/{channel.id}"))


def test_digest_page_renders(client, db):
    digest = seeded_digest(db)
    assert_page(client.get(f"/digests/{digest.id}"))


def test_story_page_renders(client, db):
    digest = seeded_digest(db)
    story = stories_make(db)
    post = digest_post(db, digest_channel(db, 32), 12)
    stories_link(db, story, digest, post)
    assert_page(client.get(f"/stories/{story.id}"))


def test_question_page_renders(client, db):
    question = create_question(db, "Будет ли рост?", "Рост выше 2%", local_today())
    position(db, make_channel(db, 33), 1, question, 0.6)
    assert_page(client.get(f"/questions/{question.id}"))
    merged = create_question(db, "Слитый вопрос")
    merged.merged_into_id = question.id
    db.flush()
    assert_page(client.get(f"/questions/{merged.id}"))


def test_question_edges_page_renders(client, db):
    assert_page(client.get("/questions/edges"))
    first = create_question(db, "Первый вопрос")
    second = create_question(db, "Второй вопрос")
    add_edge(db, first.id, second.id, "implies")
    response = client.get("/questions/edges")
    assert_page(response)
    assert "Первый вопрос" in response.text


@pytest.mark.parametrize("status", ["draft", "approved", "publishing", "published"])
def test_draft_page_renders(client, db, status):
    digest = seeded_digest(db)
    draft = drafts_make(db, digest, status=status)
    assert_page(client.get(f"/drafts/{draft.id}"))


def test_drafts_list_renders_with_rows(client, db):
    digest = seeded_digest(db)
    drafts_make(db, digest)
    assert_page(client.get("/drafts"))


def test_metric_pages_render(client, db):
    metric = metrics_make(db)
    assert_page(client.get(f"/metrics/{metric.id}"))
    assert_page(client.get(f"/metrics/{metric.id}/edit"))
    assert_page(client.get("/metrics/new"))
    assert_page(client.get("/metrics"))


def test_prompt_pages_render(client, db):
    prompt = prompts_make(db, "extraction", active=True)
    assert_page(client.get(f"/prompts/{prompt.id}"))
    assert_page(client.get("/prompts/extraction/new"))
    assert_page(client.get("/prompts"))


def test_gold_pages_render(client, db):
    item = gold_make(db)
    assert_page(client.get(f"/gold/{item.id}"))
    assert_page(client.get("/gold"))


@pytest.mark.parametrize("tab", ["due", "all", "unverifiable", "rating"])
def test_forecasts_tabs_render(client, db, tab):
    forecasts_seed(db)
    assert_page(client.get("/forecasts", params={"tab": tab}))


def test_settings_page_with_data_renders(client, db):
    add_usage(db, 1.5)
    assert_page(client.get("/settings"))


def test_llm_page_with_data_renders(client, db):
    provider = reg.create_provider(
        db, name="Smoke", kind="openai_compat", base_url="https://s.example/v1", api_key="sk-smoke"
    )
    reg.set_provider_check(db, provider.id, "ок", datetime.now(UTC))
    assert_page(client.get("/llm"))


@pytest.mark.parametrize("status", ["authorized", "code_sent", "password_needed", "disabled"])
def test_dev_page_with_data_renders(client, db, status):
    dev_account(db, status=status)
    bot = dev_bot(db)
    dev_notify(db, bot)
    assert_page(client.get("/dev"))


def test_question_graph_page_renders(client, db):
    first = create_question(db, "Первый вопрос")
    second = create_question(db, "Второй вопрос")
    assert_page(client.get(f"/questions/{first.id}/graph"))  # no edges: one node
    add_edge(db, first.id, second.id, "implies")
    response = client.get(f"/questions/{first.id}/graph")
    assert_page(response)
    assert "Второй вопрос" in response.text
    merged = create_question(db, "Слитый вопрос")
    merged.merged_into_id = first.id
    db.flush()
    assert_page(client.get(f"/questions/{merged.id}/graph"))
