import re
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.base import Base
from core.db.models import (
    Channel,
    Digest,
    Draft,
    Extraction,
    Forecast,
    GoldItem,
    GoldRun,
    MetricValue,
    Post,
    Prompt,
    PromptSnapshot,
)
from core.llm_gateway import BudgetExceeded, LLMError, LLMRejected, LLMResult, PeakHoursDeferred
from core.llm_gateway import registry as reg
from core.prompts import PROMPT_TEXT_MAX, activate, create_version, save_snapshot
from tests.test_llm_registry import new_model, new_provider, route
from web.app import app
from web.deps import get_llm, get_session
from web.routes.prompts import (
    KIND_LABELS,
    average_share,
    extraction_view,
    kind_label,
    share_label,
    trial_posts,
)


@pytest.fixture
def client(db: Session, monkeypatch) -> Iterator[TestClient]:
    monkeypatch.setattr("web.templating.session_factory", lambda: nullcontext(db))
    app.dependency_overrides[get_session] = lambda: db
    yield TestClient(app, follow_redirects=False)
    app.dependency_overrides.clear()


def active_ids(db: Session, kind: str) -> list[int]:
    db.expire_all()
    return list(db.scalars(select(Prompt.id).where(Prompt.kind == kind, Prompt.is_active)))


def make_version(db: Session, kind="extraction", text="Текст промпта", active=False, note=None):
    prompt = create_version(db, kind, text, note)
    if active:
        activate(db, prompt.id)
    db.commit()
    return prompt


# --- Pure helpers ---


def test_labels():
    assert kind_label("extraction") == "Извлечение"
    assert kind_label("draft") == "Черновик поста"
    assert kind_label("unknown") == "unknown"
    assert len(KIND_LABELS) == 10
    assert kind_label("theses") == "Тезисы"
    assert kind_label("forecast_link") == "Привязка прогнозов к вопросам"
    assert kind_label("outcome_hint") == "Подсказка исходов"
    assert kind_label("channel_view") == "Взгляд автора"
    assert share_label(None) == "—"
    assert share_label(0.953) == "95%"


# --- List page ---


def test_prompts_page_empty_kinds(client):
    response = client.get("/prompts")

    assert response.status_code == 200
    assert "Нет версий (стартовый файл ещё не загружен)" in response.text
    for label in KIND_LABELS.values():
        assert label in response.text


def test_prompts_page_lists_versions_with_extraction_stats(client, db):
    v1 = make_version(db, text="первая", note="первая заметка")
    v2 = make_version(db, text="вторая", active=True)
    channel = Channel(tg_id=7001, username="prompts_page")
    db.add(channel)
    db.flush()
    post = Post(
        channel_id=channel.id, tg_msg_id=1, date=datetime(2026, 11, 8, tzinfo=UTC), text="t"
    )
    db.add(post)
    db.flush()
    digest = save_snapshot(db, "prefix", v1.id)
    db.flush()
    db.add(
        Extraction(
            post_id=post.id,
            snapshot_hash=digest,
            model="m",
            data={},
            quote_ok_share=0.9,
            review="wrong",
            is_current=True,
        )
    )
    db.commit()

    html = client.get("/prompts").text

    assert f'href="/prompts/{v1.id}"' in html and f'href="/prompts/{v2.id}"' in html
    assert "первая заметка" in html
    assert "90%" in html  # quote share of v1
    # Only the inactive version has the activation button.
    assert f"/prompts/{v1.id}/activate" in html
    assert f"/prompts/{v2.id}/activate" not in html
    assert "✓" in html


# --- Version page ---


def test_prompt_page_shows_text_and_stats(client, db):
    prompt = make_version(db, text="Ты аналитик <b>и всё</b>", active=True, note="стартовая")

    html = client.get(f"/prompts/{prompt.id}").text

    assert "Ты аналитик &lt;b&gt;и всё&lt;/b&gt;" in html  # escaped
    assert "(активна)" in html
    assert "стартовая" in html
    assert "Извлечений: 0" in html
    assert "/activate" not in html  # already active


def test_prompt_page_other_kind_has_no_stats_and_unknown_is_404(client, db):
    prompt = make_version(db, kind="digest", text="свод")

    html = client.get(f"/prompts/{prompt.id}").text

    assert "Извлечений" not in html
    assert f"/prompts/{prompt.id}/activate" in html
    assert client.get("/prompts/999999").status_code == 404


# --- New version ---


def test_new_form_prefills_active_text(client, db):
    make_version(db, text="старая неактивная")
    make_version(db, text="Активный текст для правки", active=True)

    response = client.get("/prompts/extraction/new")

    assert response.status_code == 200
    assert "Активный текст для правки" in response.text
    assert "старая неактивная" not in response.text


def test_new_form_without_versions_is_empty(client):
    response = client.get("/prompts/profile/new")

    assert response.status_code == 200
    assert "ещё нет версий" in response.text
    assert client.get("/prompts/nonsense/new").status_code == 404


def test_create_version(client, db):
    make_version(db, text="v1", active=True)

    response = client.post(
        "/prompts/extraction", data={"text": "Новый текст v2", "note": " исправил "}
    )

    assert response.status_code == 303
    db.expire_all()
    new = db.scalar(select(Prompt).where(Prompt.kind == "extraction", Prompt.version == 2))
    assert response.headers["location"] == f"/prompts/{new.id}"
    assert new.text == "Новый текст v2"
    assert new.note == "исправил"
    assert new.is_active is False  # created inactive
    assert db.scalar(select(func.count()).where(Prompt.kind == "extraction")) == 2
    assert active_ids(db, "extraction") != [new.id]


def test_create_version_from_nothing(client, db):
    response = client.post("/prompts/draft", data={"text": "Черновик с нуля", "note": ""})

    assert response.status_code == 303
    db.expire_all()
    created = db.scalar(select(Prompt).where(Prompt.kind == "draft"))
    assert created.version == 1 and created.note is None


def test_create_version_rejects_empty_text(client, db):
    response = client.post("/prompts/extraction", data={"text": "  \n ", "note": "заметка"})

    assert response.status_code == 400
    assert "Введите текст промпта." in response.text
    assert "заметка" in response.text  # the form keeps the input
    assert db.scalar(select(func.count()).select_from(Prompt)) == 0


def test_create_version_too_long_text_is_400(client, db):
    response = client.post("/prompts/extraction", data={"text": "я" * (PROMPT_TEXT_MAX + 1)})

    assert response.status_code == 400
    assert "не длиннее" in response.text
    assert db.scalar(select(func.count()).select_from(Prompt)) == 0


def test_create_version_unknown_kind_is_404(client, db):
    response = client.post("/prompts/nonsense", data={"text": "x"})

    assert response.status_code == 404
    assert db.scalar(select(func.count()).select_from(Prompt)) == 0


# --- Activation ---


def test_activate_plain_post_redirects(client, db):
    old = make_version(db, text="old", active=True)
    new = make_version(db, text="new")

    response = client.post(f"/prompts/{new.id}/activate")

    assert response.status_code == 303
    assert response.headers["location"] == "/prompts"
    assert active_ids(db, "extraction") == [new.id]
    assert old.id not in active_ids(db, "extraction")


def test_activate_htmx_returns_kind_block(client, db):
    old = make_version(db, text="old", active=True)
    new = make_version(db, text="new")
    other = make_version(db, kind="digest", text="digest", active=True)

    response = client.post(f"/prompts/{new.id}/activate", headers={"HX-Request": "true"})

    assert response.status_code == 200
    assert 'id="prompts-extraction"' in response.text
    assert "<html" not in response.text  # a fragment, not the whole page
    assert f"/prompts/{old.id}/activate" in response.text  # the old one can be activated back
    assert f"/prompts/{new.id}/activate" not in response.text
    assert active_ids(db, "extraction") == [new.id]
    assert active_ids(db, "digest") == [other.id]  # other kinds are untouched


def test_activate_unknown_is_404(client):
    assert client.post("/prompts/999999/activate").status_code == 404


def test_prompts_is_not_a_stub(client):
    assert "раздел появится" not in client.get("/prompts").text.lower()


# --- Trial run of an extraction version ---

POST_RE = re.compile(r'\{"id": (\d+), "date"')  # posts go to the model as a JSON array


class FakeLLM:
    """Answers every post of the call; items of `script` (dict answer or exception) go first."""

    def __init__(self, *script, cost=0.01):
        self.script = list(script)
        self.cost = cost
        self.calls: list[dict] = []

    def __call__(self, session, **kwargs):
        ids = [int(i) for i in POST_RE.findall(kwargs["user"])]
        self.calls.append({**kwargs, "ids": ids})
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, Exception):
                raise item
            if item is not None:
                return LLMResult(text="", data=item, cost_usd=self.cost, model="fake-model")
        data = {"posts": [new_answer(i) for i in ids]}
        return LLMResult(text="", data=data, cost_usd=self.cost, model="fake-model")


def new_answer(post_id: int, **kw) -> dict:
    answer = {
        "post_id": post_id,
        "skip": False,
        "summary": f"НОВЫЙ итог {post_id}",
        "claims": [
            {"id": "c1", "kind": "fact", "text": "Новый факт", "quote": f"Текст поста {post_id}"},
            {
                "id": "c2",
                "kind": "forecast",
                "text": "Новый прогноз",
                "quote": "выдуманная цитата",
                "confidence": 4,
                "forecast": {"deadline_text": "к весне"},
            },
        ],
    }
    return answer | kw


def use_llm(llm) -> None:
    app.dependency_overrides[get_llm] = lambda: llm


def trial_setup(db: Session, n=3, status="done"):
    prompt = make_version(db, text="Новая версия промпта", active=False)
    channel = Channel(tg_id=8001, username="trialch", title="Канал проб", status="active")
    db.add(channel)
    db.flush()
    posts = []
    for i in range(n):
        post = Post(
            channel_id=channel.id,
            tg_msg_id=i + 1,
            date=datetime(2026, 11, 1, tzinfo=UTC) + timedelta(hours=i),
            text=f"Текст поста {i + 1}",
            url=f"https://t.me/trialch/{i + 1}",
            status=status,
        )
        db.add(post)
        posts.append(post)
    db.flush()
    return prompt, channel, posts


def add_current_extraction(db: Session, post: Post, share=0.5, review=None, data=None):
    digest = save_snapshot(db, "old prefix", None)
    db.flush()
    db.add(
        Extraction(
            post_id=post.id,
            snapshot_hash=digest,
            model="old-model",
            data=data
            or {
                "summary": f"СТАРЫЙ итог {post.id}",
                "claims": [{"id": "c1", "kind": "fact", "text": "Старый факт", "quote_ok": True}],
            },
            quote_ok_share=share,
            review=review,
            is_current=True,
        )
    )
    db.flush()


def counts(db: Session) -> tuple:
    return tuple(
        db.scalar(select(func.count()).select_from(model))
        for model in (Extraction, Forecast, MetricValue, PromptSnapshot)
    )


def run_trial(client, prompt, channel, mode="last"):
    return client.post(f"/prompts/{prompt.id}/trial", data={"channel_id": channel.id, "mode": mode})


def test_extraction_view_and_average_share():
    data = {
        "summary": "итог",
        "claims": [
            {"kind": "fact", "text": "Ф", "quote_ok": True},
            {
                "kind": "forecast",
                "text": "П",
                "quote_ok": False,
                "confidence": 3,
                "forecast": {"deadline": "2027-01-01"},
            },
        ],
    }

    view = extraction_view(data, 0.5)

    assert view["summary"] == "итог" and view["share"] == 0.5 and not view["skip"]
    assert [c["text"] for c in view["claims"]] == ["Ф"]
    assert view["forecasts"][0]["deadline"] == "2027-01-01"
    assert view["forecasts"][0]["confidence"] == 3
    assert extraction_view(None, None) is None
    assert average_share([None, 0.5, 1.0]) == 0.75
    assert average_share([None]) is None


def test_trial_posts_last_and_review(db):
    prompt, channel, posts = trial_setup(db, n=25)
    posts[0].text = ""  # no text: never in the sample
    posts[1].status = "new"
    db.flush()

    sample = trial_posts(db, channel.id, "last")

    assert len(sample) == 20
    assert sample[0].id == posts[-1].id  # the newest first
    assert posts[0].id not in {p.id for p in sample} and posts[1].id not in {p.id for p in sample}

    add_current_extraction(db, posts[10], review="wrong")
    add_current_extraction(db, posts[11])  # no review mark
    assert [p.id for p in trial_posts(db, channel.id, "review")] == [posts[10].id]
    assert trial_posts(db, channel.id + 999, "last") == []


def test_prompt_page_has_extraction_trial_form_only_for_extraction(client, db):
    prompt, channel, posts = trial_setup(db)
    other = make_version(db, kind="digest", text="свод")

    page = client.get(f"/prompts/{prompt.id}").text

    assert f'hx-post="/prompts/{prompt.id}/trial"' in page
    assert f'hx-get="/prompts/{prompt.id}/trial/estimate"' in page
    assert "Канал проб" in page and "3 поста" in page
    other_page = client.get(f"/prompts/{other.id}").text
    assert f'hx-post="/prompts/{other.id}/trial"' not in other_page


def test_trial_estimate_fragment(client, db):
    prompt, channel, posts = trial_setup(db, n=4)
    url = f"/prompts/{prompt.id}/trial/estimate"

    html = client.get(url, params={"channel_id": channel.id, "mode": "last"}).text
    assert "Запустить (≈ $0.0020, 4 поста)" in html
    assert "<html" not in html

    empty = client.get(url, params={"channel_id": channel.id, "mode": "review"}).text
    assert "Нет подходящих постов." in empty and "disabled" in empty
    assert client.get(url, params={"mode": "nonsense"}).status_code == 400
    other = make_version(db, kind="digest", text="свод")
    assert client.get(f"/prompts/{other.id}/trial/estimate").status_code == 400


def test_trial_run_shows_comparison_and_writes_nothing(client, db):
    prompt, channel, posts = trial_setup(db)
    add_current_extraction(db, posts[0], share=0.5)  # the other posts have no extraction
    db.commit()
    before = counts(db)
    llm = FakeLLM(cost=0.03)
    use_llm(llm)

    response = run_trial(client, prompt, channel)

    assert response.status_code == 200
    html = response.text
    assert "СТАРЫЙ итог" in html and "Старый факт" in html  # the saved extraction
    assert "НОВЫЙ итог" in html and "Новый факт" in html and "Новый прогноз" in html
    assert "к весне" in html and "уверенность 4" in html
    assert "Извлечения нет" in html  # posts without a saved extraction
    assert "✓" in html and "✗" in html  # found and not found quotes
    assert "50%" in html  # the saved share; the new one is 1 of 2 quotes
    assert "Цена прогона: <b>$0.0300</b>" in html
    assert "постов: 3" in html
    # the call: the explicit version, daily priority, trial purpose, no metrics block
    assert len(llm.calls) == 1
    call = llm.calls[0]
    assert (call["purpose"], call["priority"], call["items"]) == ("extraction_trial", "daily", 3)
    assert "Новая версия промпта" in call["system"]
    # nothing is written
    db.expire_all()
    assert counts(db) == before
    assert all(p.status == "done" for p in posts)


def second_model(db: Session, **over):
    """An enabled model of another provider; the commit keeps it across a rolled back request."""
    model = new_model(db, new_provider(db), name="other-m", label="Другая модель", **over)
    db.commit()
    return model


def test_trial_run_without_model_id_calls_as_before_and_shows_the_model(client, db):
    prompt, channel, posts = trial_setup(db)
    db.commit()
    llm = FakeLLM()
    use_llm(llm)

    response = run_trial(client, prompt, channel)

    assert response.status_code == 200
    assert all("model_id" not in call for call in llm.calls)
    assert "Модель: <b>DeepSeek Flash</b> (deepseek-flash)" in response.text


def test_trial_run_empty_model_id_means_not_set(client, db):
    prompt, channel, posts = trial_setup(db)
    db.commit()
    llm = FakeLLM()
    use_llm(llm)

    response = client.post(
        f"/prompts/{prompt.id}/trial",
        data={"channel_id": channel.id, "mode": "last", "model_id": ""},
    )

    assert response.status_code == 200
    assert all("model_id" not in call for call in llm.calls)


def test_trial_run_with_model_id_passes_it_to_the_gateway(client, db):
    prompt, channel, posts = trial_setup(db)
    model = second_model(db)
    llm = FakeLLM()
    use_llm(llm)

    response = client.post(
        f"/prompts/{prompt.id}/trial",
        data={"channel_id": channel.id, "mode": "last", "model_id": str(model.id)},
    )

    assert response.status_code == 200
    assert llm.calls and all(call["model_id"] == model.id for call in llm.calls)
    assert "Модель: <b>Другая модель</b> (other-m)" in response.text
    assert "Цена прогона:" in response.text


def test_trial_run_disabled_missing_or_bad_model_answers_400_without_a_call(client, db):
    prompt, channel, posts = trial_setup(db)
    model = second_model(db)
    reg.set_model_enabled(db, model.id, False)
    db.commit()
    llm = FakeLLM()
    use_llm(llm)

    for raw, text in [
        (str(model.id), "выключена"),
        ("999999", "не найдена"),
        ("abc", "Неверная модель"),
    ]:
        response = client.post(
            f"/prompts/{prompt.id}/trial",
            data={"channel_id": channel.id, "mode": "last", "model_id": raw},
        )
        assert response.status_code == 400, raw
        assert text in response.text, raw
    assert llm.calls == []


def test_prompt_page_model_select_has_enabled_models_and_selects_the_assigned(client, db):
    prompt, channel, posts = trial_setup(db)
    assigned = second_model(db)
    off = new_model(db, new_provider(db, name="Third"), name="off-m", label="Выключенная")
    reg.set_model_enabled(db, off.id, False)
    reg.save_routes(db, route(db, extraction=assigned.id))
    db.commit()

    page = client.get(f"/prompts/{prompt.id}").text

    assert 'name="model_id"' in page
    assert f'<option value="{assigned.id}" selected>Другая модель</option>' in page
    assert re.search(r'<option value="\d+">DeepSeek Flash</option>', page)  # not assigned
    assert "Выключенная" not in page


def test_trial_run_review_mode_uses_reviewed_posts(client, db):
    prompt, channel, posts = trial_setup(db)
    add_current_extraction(db, posts[1], review="wrong")
    add_current_extraction(db, posts[2])
    db.commit()
    llm = FakeLLM()
    use_llm(llm)

    response = run_trial(client, prompt, channel, "review")

    assert response.status_code == 200
    assert llm.calls[0]["ids"] == [posts[1].id]
    assert "постов: 1" in response.text


def test_trial_run_splits_into_batches_of_eight(client, db):
    prompt, channel, posts = trial_setup(db, n=20)
    llm = FakeLLM()
    use_llm(llm)

    response = run_trial(client, prompt, channel)

    assert response.status_code == 200
    assert [len(c["ids"]) for c in llm.calls] == [8, 8, 4]
    assert "постов: 20" in response.text
    assert "Цена прогона: <b>$0.0300</b>" in response.text  # 3 calls of 0.01


def test_trial_run_failed_batch_shows_error_for_its_posts(client, db):
    prompt, channel, posts = trial_setup(db, n=10)
    bad = {"items": []}  # wrong structure: both attempts fail
    llm = FakeLLM(bad, bad)  # the first batch (the 8 newest posts) fails twice
    use_llm(llm)

    response = run_trial(client, prompt, channel)

    assert response.status_code == 200
    html = response.text
    assert html.count("Модель ответила неверно") == 8
    assert html.count("НОВЫЙ итог") == 2  # the second batch went through
    assert "постов: 10" in html


def test_trial_run_posts_not_returned_show_error(client, db):
    prompt, channel, posts = trial_setup(db, n=10)
    forgot = {"posts": []}  # the model forgot all posts, the repeat forgets them too
    llm = FakeLLM(forgot, forgot)
    use_llm(llm)

    response = run_trial(client, prompt, channel)

    assert response.status_code == 200
    html = response.text
    assert html.count("Модель не вернула результат по посту") == 8
    assert html.count("НОВЫЙ итог") == 2
    assert "постов: 10" in html


def test_trial_run_rejected_post_shows_error_and_others_results(client, db):
    prompt, channel, posts = trial_setup(db, n=5)
    db.commit()
    before = counts(db)
    bad = posts[2]  # one post makes the API reject every batch it is in
    calls: list[list[int]] = []

    def llm(session, **kwargs):
        ids = [int(i) for i in POST_RE.findall(kwargs["user"])]
        calls.append(ids)
        if bad.id in ids:
            raise LLMRejected("Запрос отклонён DeepSeek (HTTP 400): Content Exists Risk")
        data = {"posts": [new_answer(i) for i in ids]}
        return LLMResult(text="", data=data, cost_usd=0.01, model="fake-model")

    use_llm(llm)

    response = run_trial(client, prompt, channel)

    assert response.status_code == 200
    html = response.text
    assert html.count("Content Exists Risk") == 1
    assert html.count("НОВЫЙ итог") == 4
    assert "постов: 5" in html
    assert "не обработано" not in html
    assert [bad.id] in calls  # the batch was halved down to the rejected post
    db.expire_all()
    assert counts(db) == before
    assert all(p.status == "done" and p.error is None for p in posts)


@pytest.mark.parametrize(
    "error, text",
    [
        (BudgetExceeded("limit"), "Месячный лимит расходов на LLM исчерпан."),
        (PeakHoursDeferred("peak"), "Сейчас часы пик"),
        (LLMError("boom"), "Ошибка обращения к LLM: boom"),
    ],
)
def test_trial_run_gateway_error_without_results_answers_400(client, db, error, text):
    prompt, channel, posts = trial_setup(db)
    db.commit()
    before = counts(db)
    use_llm(FakeLLM(error))

    response = run_trial(client, prompt, channel)

    assert response.status_code == 400
    assert text in response.text
    assert counts(db) == before


def test_trial_run_gateway_error_after_a_batch_keeps_finished_rows(client, db):
    prompt, channel, posts = trial_setup(db, n=10)
    use_llm(FakeLLM(None, BudgetExceeded("limit")))  # the first batch answers, the second stops

    response = run_trial(client, prompt, channel)

    assert response.status_code == 200
    html = response.text
    assert "Месячный лимит расходов на LLM исчерпан." in html
    assert "не обработано: 2" in html
    assert html.count("НОВЫЙ итог") == 8
    assert "постов: 8" in html


def test_trial_run_bad_input(client, db):
    prompt, channel, posts = trial_setup(db)
    db.commit()
    llm = FakeLLM()
    use_llm(llm)

    no_channel = client.post(f"/prompts/{prompt.id}/trial", data={"mode": "last"})
    assert no_channel.status_code == 400 and "Выберите канал." in no_channel.text
    no_posts = run_trial(client, prompt, channel, "review")
    assert no_posts.status_code == 400 and "Нет подходящих постов." in no_posts.text
    assert client.post(f"/prompts/{prompt.id}/trial", data={"mode": "x"}).status_code == 400
    assert client.post("/prompts/999999/trial", data={"mode": "last"}).status_code == 404
    other = make_version(db, kind="digest", text="свод")
    assert run_trial(client, other, channel).status_code == 400
    assert llm.calls == []


# --- Trial run of a digest version ---


def table_counts(db: Session) -> dict[str, int]:
    """Row counts of all tables except llm_usage (the gateway writes there)."""
    db.expire_all()
    return {
        table.name: db.scalar(select(func.count()).select_from(table))
        for table in Base.metadata.sorted_tables
        if table.name != "llm_usage"
    }


def digest_trial_setup(db: Session):
    """A digest of two posts (one story) and a not yet active digest prompt version."""
    prompt = make_version(db, kind="digest", text="Промпт сводки, новая версия")
    channel = Channel(tg_id=8101, username="dtrial", title="Канал сводки", status="active")
    db.add(channel)
    db.flush()
    posts = [
        Post(
            channel_id=channel.id,
            tg_msg_id=i + 1,
            date=datetime(2026, 11, 1, tzinfo=UTC) + timedelta(hours=i),
            text=f"Текст поста {i + 1}",
            url=f"https://t.me/dtrial/{i + 1}",
            status="done",
        )
        for i in range(2)
    ]
    db.add_all(posts)
    db.flush()
    for post in posts:
        add_current_extraction(db, post)
    digest = Digest(
        created_at=datetime(2026, 11, 2, 8, 0, tzinfo=UTC),
        period_from=datetime(2026, 11, 1, tzinfo=UTC),
        period_to=datetime(2026, 11, 2, 8, 0, tzinfo=UTC),
        content={
            "stories": [
                {
                    "key": "old-story",
                    "title": "СТАРЫЙ сюжет",
                    "what_happened": "Старое событие",
                    "positions": [
                        {
                            "channel_id": channel.id,
                            "post_ids": [posts[0].id],
                            "text": "Старая позиция",
                        }
                    ],
                }
            ],
            "input_posts": 2,
        },
    )
    db.add(digest)
    db.flush()
    for post in posts:
        post.digest_id = digest.id
    db.commit()
    return prompt, channel, posts, digest


class DigestFakeLLM:
    def __init__(self, answer):
        self.answer = answer
        self.calls: list[dict] = []

    def __call__(self, session, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.answer, Exception):
            raise self.answer
        return LLMResult(text="", data=self.answer, cost_usd=0.02, model="fake-model")


def new_digest_answer(channel, posts) -> dict:
    return {
        "stories": [
            {
                "key": "new-story",
                "title": "НОВЫЙ сюжет",
                "what_happened": "Новое событие",
                "positions": [
                    {
                        "channel_id": channel.id,
                        "post_ids": [posts[1].id],
                        "text": "Новая позиция",
                    }
                ],
            }
        ]
    }


def test_digest_prompt_page_shows_estimate_and_button(client, db):
    prompt, channel, posts, digest = digest_trial_setup(db)

    page = client.get(f"/prompts/{prompt.id}").text

    assert "Пробный прогон" in page
    assert f'hx-post="/prompts/{prompt.id}/trial/digest"' in page
    assert "Запустить (≈ $" in page and "2 поста" in page


def test_digest_prompt_page_without_digests_has_no_button(client, db):
    prompt = make_version(db, kind="digest", text="свод")

    page = client.get(f"/prompts/{prompt.id}").text

    assert "Сводок ещё нет." in page
    assert "/trial/digest" not in page


def test_digest_trial_shows_old_and_new_stories_and_writes_nothing(client, db):
    prompt, channel, posts, digest = digest_trial_setup(db)
    before = table_counts(db)
    llm = DigestFakeLLM(new_digest_answer(channel, posts))
    use_llm(llm)

    response = client.post(f"/prompts/{prompt.id}/trial/digest")

    assert response.status_code == 200
    html = response.text
    assert "Сюжеты сводки от" in html and "Новая версия" in html
    assert "СТАРЫЙ сюжет" in html and "Старое событие" in html and "Старая позиция" in html
    assert "НОВЫЙ сюжет" in html and "Новое событие" in html and "Новая позиция" in html
    assert "Канал сводки" in html
    assert "Цена прогона: <b>$0.0200</b>" in html and "постов на входе: 2" in html
    assert len(llm.calls) == 1
    assert (llm.calls[0]["purpose"], llm.calls[0]["priority"]) == ("digest_trial", "daily")
    assert "новая версия" in llm.calls[0]["system"]
    assert table_counts(db) == before


def test_digest_trial_without_digests_answers_400(client, db):
    prompt = make_version(db, kind="digest", text="свод")
    llm = DigestFakeLLM({"stories": []})
    use_llm(llm)

    response = client.post(f"/prompts/{prompt.id}/trial/digest")

    assert response.status_code == 400
    assert "Сводок ещё нет" in response.text
    assert llm.calls == []


@pytest.mark.parametrize(
    "error, text",
    [
        (BudgetExceeded("limit"), "Месячный лимит расходов на LLM исчерпан."),
        (PeakHoursDeferred("peak"), "Сейчас часы пик"),
        (LLMError("boom"), "Ошибка обращения к LLM: boom"),
    ],
)
def test_digest_trial_gateway_errors_answer_400(client, db, error, text):
    prompt, channel, posts, digest = digest_trial_setup(db)
    before = table_counts(db)
    use_llm(DigestFakeLLM(error))

    response = client.post(f"/prompts/{prompt.id}/trial/digest")

    assert response.status_code == 400
    assert text in response.text
    assert table_counts(db) == before


def test_digest_trial_unusable_answer_answers_400(client, db):
    prompt, channel, posts, digest = digest_trial_setup(db)
    use_llm(DigestFakeLLM({"nope": 1}))

    response = client.post(f"/prompts/{prompt.id}/trial/digest")

    assert response.status_code == 400
    assert "Не удалось получить сводку от модели" in response.text


def test_trial_routes_check_the_prompt_kind(client, db):
    prompt, channel, posts, digest = digest_trial_setup(db)
    extraction_prompt = make_version(db, kind="extraction", text="извлечение")
    llm = DigestFakeLLM({"stories": []})
    use_llm(llm)

    assert client.post(f"/prompts/{extraction_prompt.id}/trial/digest").status_code == 400
    assert client.get(f"/prompts/{prompt.id}/trial/estimate").status_code == 400
    assert run_trial(client, prompt, channel).status_code == 400
    assert client.post("/prompts/999999/trial/digest").status_code == 404
    assert llm.calls == []


# --- Trial run of profile and draft versions ---


def profile_trial_setup(db: Session, with_profile=True):
    """A channel with two analyzed posts, a saved profile and a not yet active profile version."""
    prompt = make_version(db, kind="profile", text="Промпт профиля, новая версия")
    channel = Channel(tg_id=8201, username="ptrial", title="Канал профиля", status="active")
    db.add(channel)
    db.flush()
    posts = []
    for i in range(2):
        post = Post(
            channel_id=channel.id,
            tg_msg_id=i + 1,
            date=datetime(2026, 11, 1, tzinfo=UTC) + timedelta(hours=i),
            text=f"Текст поста {i + 1}",
            url=f"https://t.me/ptrial/{i + 1}",
            status="done",
        )
        db.add(post)
        posts.append(post)
    db.flush()
    for post in posts:
        add_current_extraction(db, post)
    if with_profile:
        channel.profile = {
            "stats": {},
            "answer": {
                "actual_role": "СТАРАЯ роль",
                "verdict": "confirmed",
                "suggested_role": None,
                "text": "СТАРЫЙ вывод",
                "strengths": ["старая сила"],
                "weaknesses": [],
                "examples": [],
            },
            "sample_ids": [],
            "model": "old-model",
            "cost_usd": 0.01,
        }
        channel.profile_text = "СТАРЫЙ вывод"
        channel.profile_verdict = "confirmed"
    db.commit()
    return prompt, channel, posts


def new_profile_answer() -> dict:
    return {
        "actual_role": "НОВАЯ роль",
        "verdict": "partial",
        "suggested_role": None,
        "text": "НОВЫЙ вывод",
        "strengths": ["новая сила"],
        "weaknesses": ["новая слабость"],
        "examples": [],
    }


def run_profile_trial(client, prompt, channel):
    return client.post(f"/prompts/{prompt.id}/trial/profile", data={"channel_id": channel.id})


def test_profile_prompt_page_shows_channel_select_and_estimate(client, db):
    prompt, channel, posts = profile_trial_setup(db)
    db.add(Channel(tg_id=8202, username="newch", title="Новый канал", status="new"))
    db.commit()

    page = client.get(f"/prompts/{prompt.id}").text

    assert "Пробный прогон" in page
    assert f'hx-post="/prompts/{prompt.id}/trial/profile"' in page
    assert "Канал профиля" in page and "Новый канал" not in page
    assert "Запустить (≈ $" in page
    assert "/trial/draft" not in page and "/trial/digest" not in page


def test_profile_prompt_page_without_channels_has_no_button(client, db):
    prompt = make_version(db, kind="profile", text="профиль")

    page = client.get(f"/prompts/{prompt.id}").text

    assert "Нет каналов с профилем или активных." in page
    assert "/trial/profile" not in page


def test_profile_trial_shows_old_and_new_and_changes_nothing(client, db):
    prompt, channel, posts = profile_trial_setup(db)
    before = table_counts(db)
    old_profile = dict(channel.profile)
    llm = DigestFakeLLM(new_profile_answer())
    use_llm(llm)

    response = run_profile_trial(client, prompt, channel)

    assert response.status_code == 200
    html = response.text
    assert "Текущий профиль" in html and "Новая версия" in html
    assert "СТАРЫЙ вывод" in html and "СТАРАЯ роль" in html and "старая сила" in html
    assert "НОВЫЙ вывод" in html and "НОВАЯ роль" in html and "новая слабость" in html
    assert "роль подтверждается частично" in html
    assert "профиль канала не изменён" in html
    assert "<b>$0.0200</b>" in html
    assert len(llm.calls) == 1
    assert (llm.calls[0]["purpose"], llm.calls[0]["priority"]) == ("profile_trial", "daily")
    assert "новая версия" in llm.calls[0]["system"]
    assert table_counts(db) == before
    db.expire_all()
    assert db.get(Channel, channel.id).profile == old_profile
    assert db.get(Channel, channel.id).profile_text == "СТАРЫЙ вывод"


def test_profile_trial_channel_without_profile(client, db):
    prompt, channel, posts = profile_trial_setup(db, with_profile=False)
    use_llm(DigestFakeLLM(new_profile_answer()))

    response = run_profile_trial(client, prompt, channel)

    assert response.status_code == 200
    assert "Профиля ещё нет." in response.text and "НОВЫЙ вывод" in response.text
    db.expire_all()
    assert db.get(Channel, channel.id).profile is None


def test_profile_trial_old_profile_with_error_is_shown(client, db):
    prompt, channel, posts = profile_trial_setup(db, with_profile=False)
    channel.profile = {"stats": {}, "answer": None, "error": "СТАРАЯ ошибка модели"}
    db.commit()
    use_llm(DigestFakeLLM(new_profile_answer()))

    response = run_profile_trial(client, prompt, channel)

    assert response.status_code == 200
    assert "СТАРАЯ ошибка модели" in response.text and "НОВЫЙ вывод" in response.text


def test_profile_trial_without_channel_answers_400(client, db):
    prompt, channel, posts = profile_trial_setup(db)
    llm = DigestFakeLLM(new_profile_answer())
    use_llm(llm)

    no_param = client.post(f"/prompts/{prompt.id}/trial/profile")
    unknown = client.post(f"/prompts/{prompt.id}/trial/profile", data={"channel_id": 999999})

    assert no_param.status_code == 400 and "Выберите канал." in no_param.text
    assert unknown.status_code == 400 and "Выберите канал." in unknown.text
    assert llm.calls == []


def test_profile_trial_no_channels_at_all_answers_400(client, db):
    prompt = make_version(db, kind="profile", text="профиль")
    use_llm(DigestFakeLLM(new_profile_answer()))

    response = client.post(f"/prompts/{prompt.id}/trial/profile")

    assert response.status_code == 400 and "Нет каналов." in response.text


def test_profile_trial_channel_without_analyzed_posts_answers_400(client, db):
    prompt, channel, posts = profile_trial_setup(db)
    for post in posts:
        post.status = "new"
    db.commit()
    llm = DigestFakeLLM(new_profile_answer())
    use_llm(llm)

    response = run_profile_trial(client, prompt, channel)

    assert response.status_code == 400
    assert "нет разобранных постов" in response.text
    assert llm.calls == []


@pytest.mark.parametrize(
    "error, text",
    [
        (BudgetExceeded("limit"), "Месячный лимит расходов на LLM исчерпан."),
        (PeakHoursDeferred("peak"), "Сейчас часы пик"),
        (LLMRejected("отказ"), "Ошибка обращения к LLM: отказ"),
        (LLMError("boom"), "Ошибка обращения к LLM: boom"),
    ],
)
def test_profile_trial_gateway_errors_answer_400(client, db, error, text):
    prompt, channel, posts = profile_trial_setup(db)
    before = table_counts(db)
    use_llm(DigestFakeLLM(error))

    response = run_profile_trial(client, prompt, channel)

    assert response.status_code == 400
    assert text in response.text
    assert table_counts(db) == before


def test_profile_trial_unusable_answer_answers_400(client, db):
    prompt, channel, posts = profile_trial_setup(db)
    use_llm(DigestFakeLLM({"nothing": 1}))

    response = run_profile_trial(client, prompt, channel)

    assert response.status_code == 400
    assert "Модель ответила неверно" in response.text
    db.expire_all()
    assert db.get(Channel, channel.id).profile["answer"]["text"] == "СТАРЫЙ вывод"


def add_draft(db: Session, digest: Digest, story_key="old-story", text="СТАРЫЙ черновик"):
    draft = Draft(digest_id=digest.id, story_key=story_key, text=text, status="approved")
    db.add(draft)
    db.commit()
    return draft


def run_draft_trial(client, prompt, story_key="old-story"):
    return client.post(f"/prompts/{prompt.id}/trial/draft", data={"story_key": story_key})


def test_draft_prompt_page_shows_story_select_and_estimate(client, db):
    digest_prompt, channel, posts, digest = digest_trial_setup(db)
    prompt = make_version(db, kind="draft", text="Промпт черновика")

    page = client.get(f"/prompts/{prompt.id}").text

    assert "Пробный прогон" in page
    assert f'hx-post="/prompts/{prompt.id}/trial/draft"' in page
    assert '<option value="old-story"' in page and "СТАРЫЙ сюжет" in page
    assert "Запустить (≈ $" in page
    assert "/trial/profile" not in page and "/trial/digest" not in page


def test_draft_prompt_page_without_digests_has_no_button(client, db):
    prompt = make_version(db, kind="draft", text="Промпт черновика")

    page = client.get(f"/prompts/{prompt.id}").text

    assert "Сводок ещё нет." in page
    assert "/trial/draft" not in page


def test_draft_trial_shows_last_draft_and_new_text_and_writes_nothing(client, db):
    digest_prompt, channel, posts, digest = digest_trial_setup(db)
    add_draft(db, digest, text="СТАРЫЙ черновик первый")
    add_draft(db, digest, text="СТАРЫЙ черновик последний")
    add_draft(db, digest, story_key="other-story", text="ЧУЖОЙ черновик")
    prompt = make_version(db, kind="draft", text="Промпт черновика, новая версия")
    before = table_counts(db)
    llm = DigestFakeLLM({"text": "НОВЫЙ текст поста"})
    use_llm(llm)

    response = run_draft_trial(client, prompt)

    assert response.status_code == 200
    html = response.text
    assert "Последний черновик этого сюжета" in html and "Новая версия" in html
    assert "СТАРЫЙ черновик последний" in html and "одобрен" in html
    assert "СТАРЫЙ черновик первый" not in html and "ЧУЖОЙ черновик" not in html
    assert "НОВЫЙ текст поста" in html
    assert len(llm.calls) == 1
    assert (llm.calls[0]["purpose"], llm.calls[0]["priority"]) == ("draft_trial", "daily")
    assert "новая версия" in llm.calls[0]["system"]
    assert table_counts(db) == before


def test_draft_trial_story_without_draft(client, db):
    digest_prompt, channel, posts, digest = digest_trial_setup(db)
    prompt = make_version(db, kind="draft", text="Промпт черновика")
    use_llm(DigestFakeLLM({"text": "НОВЫЙ текст поста"}))

    response = run_draft_trial(client, prompt)

    assert response.status_code == 200
    assert "Черновиков по этому сюжету ещё нет." in response.text
    assert "НОВЫЙ текст поста" in response.text


def test_draft_trial_without_digests_answers_400(client, db):
    prompt = make_version(db, kind="draft", text="Промпт черновика")
    llm = DigestFakeLLM({"text": "x"})
    use_llm(llm)

    response = run_draft_trial(client, prompt)

    assert response.status_code == 400
    assert "Сводок ещё нет" in response.text
    assert llm.calls == []


def test_draft_trial_bad_story_answers_400(client, db):
    digest_prompt, channel, posts, digest = digest_trial_setup(db)
    prompt = make_version(db, kind="draft", text="Промпт черновика")
    llm = DigestFakeLLM({"text": "x"})
    use_llm(llm)

    unknown = run_draft_trial(client, prompt, "no-such-story")
    empty = run_draft_trial(client, prompt, "")

    assert unknown.status_code == 400 and "нет сюжета с ключом «no-such-story»" in unknown.text
    assert empty.status_code == 400 and "Выберите сюжет." in empty.text
    assert llm.calls == []


@pytest.mark.parametrize(
    "error, text",
    [
        (BudgetExceeded("limit"), "Месячный лимит расходов на LLM исчерпан."),
        (PeakHoursDeferred("peak"), "Сейчас часы пик"),
        (LLMError("boom"), "Ошибка обращения к LLM: boom"),
    ],
)
def test_draft_trial_gateway_errors_answer_400(client, db, error, text):
    digest_prompt, channel, posts, digest = digest_trial_setup(db)
    prompt = make_version(db, kind="draft", text="Промпт черновика")
    before = table_counts(db)
    use_llm(DigestFakeLLM(error))

    response = run_draft_trial(client, prompt)

    assert response.status_code == 400
    assert text in response.text
    assert table_counts(db) == before


def test_draft_trial_unusable_answer_answers_400(client, db):
    digest_prompt, channel, posts, digest = digest_trial_setup(db)
    prompt = make_version(db, kind="draft", text="Промпт черновика")
    use_llm(DigestFakeLLM({"nope": 1}))

    response = run_draft_trial(client, prompt)

    assert response.status_code == 400
    assert "Не удалось получить черновик от модели" in response.text


def test_profile_and_draft_trial_routes_check_the_prompt_kind(client, db):
    digest_prompt, channel, posts, digest = digest_trial_setup(db)
    profile_prompt = make_version(db, kind="profile", text="профиль")
    draft_prompt = make_version(db, kind="draft", text="черновик")
    llm = DigestFakeLLM({"text": "x"})
    use_llm(llm)

    assert run_profile_trial(client, draft_prompt, channel).status_code == 400
    assert run_profile_trial(client, digest_prompt, channel).status_code == 400
    assert run_draft_trial(client, profile_prompt).status_code == 400
    assert run_draft_trial(client, digest_prompt).status_code == 400
    assert client.post(f"/prompts/{profile_prompt.id}/trial/digest").status_code == 400
    assert client.post("/prompts/999999/trial/profile").status_code == 404
    assert client.post("/prompts/999999/trial/draft").status_code == 404
    assert llm.calls == []


# --- Model choice in the digest, profile and draft trial runs ---


def trial_case(db: Session, kind: str) -> dict:
    """A prompt version of the kind, the trial URL, the form data and a fake with a good answer."""
    if kind == "digest":
        prompt, channel, posts, digest = digest_trial_setup(db)
        answer, data = new_digest_answer(channel, posts), {}
    elif kind == "profile":
        prompt, channel, posts = profile_trial_setup(db)
        answer, data = new_profile_answer(), {"channel_id": channel.id}
    else:
        digest_trial_setup(db)
        prompt = make_version(db, kind="draft", text="Промпт черновика")
        answer, data = {"text": "НОВЫЙ текст поста"}, {"story_key": "old-story"}
    db.commit()
    return {
        "prompt": prompt,
        "url": f"/prompts/{prompt.id}/trial/{kind}",
        "data": data,
        "llm": DigestFakeLLM(answer),
    }


MODEL_LINES = {  # how the result names the model
    "digest": "Модель: <b>{label}</b> ({name})",
    "profile": "модель: <b>{label}</b> ({name})",
    "draft": "модель: <b>{label}</b> ({name})",
}
TRIAL_KINDS = ["digest", "profile", "draft"]


@pytest.mark.parametrize("kind", TRIAL_KINDS)
def test_other_trials_without_model_id_call_as_before_and_show_the_model(client, db, kind):
    case = trial_case(db, kind)
    use_llm(case["llm"])

    response = client.post(case["url"], data=case["data"])
    empty = client.post(case["url"], data={**case["data"], "model_id": ""})

    assert response.status_code == 200 and empty.status_code == 200
    assert len(case["llm"].calls) == 2
    assert all("model_id" not in call for call in case["llm"].calls)
    assert MODEL_LINES[kind].format(label="DeepSeek Flash", name="deepseek-flash") in response.text
    assert "<b>$0.0200</b>" in response.text


@pytest.mark.parametrize("kind", TRIAL_KINDS)
def test_other_trials_with_model_id_pass_it_to_the_gateway(client, db, kind):
    case = trial_case(db, kind)
    model = second_model(db)
    use_llm(case["llm"])

    response = client.post(case["url"], data={**case["data"], "model_id": str(model.id)})

    assert response.status_code == 200
    assert case["llm"].calls and all(c["model_id"] == model.id for c in case["llm"].calls)
    assert MODEL_LINES[kind].format(label="Другая модель", name="other-m") in response.text
    assert "<b>$0.0200</b>" in response.text


@pytest.mark.parametrize("kind", TRIAL_KINDS)
def test_other_trials_disabled_missing_or_bad_model_answers_400_without_a_call(client, db, kind):
    case = trial_case(db, kind)
    model = second_model(db)
    reg.set_model_enabled(db, model.id, False)
    db.commit()
    use_llm(case["llm"])

    for raw, text in [
        (str(model.id), "выключена"),
        ("999999", "не найдена"),
        ("abc", "Неверная модель"),
    ]:
        response = client.post(case["url"], data={**case["data"], "model_id": raw})
        assert response.status_code == 400, raw
        assert text in response.text, raw
    assert case["llm"].calls == []


@pytest.mark.parametrize("kind", TRIAL_KINDS)
def test_other_trial_forms_have_enabled_models_and_select_the_assigned(client, db, kind):
    case = trial_case(db, kind)
    assigned = second_model(db)
    off = new_model(db, new_provider(db, name="Third"), name="off-m", label="Выключенная")
    reg.set_model_enabled(db, off.id, False)
    reg.save_routes(db, route(db, **{kind: assigned.id}))
    db.commit()

    page = client.get(f"/prompts/{case['prompt'].id}").text

    assert 'name="model_id"' in page
    assert f'<option value="{assigned.id}" selected>Другая модель</option>' in page
    assert re.search(r'<option value="\d+">DeepSeek Flash</option>', page)  # not assigned
    assert "Выключенная" not in page


# --- Gold run of an extraction version ---


def gold_setup(db: Session, n=3):
    prompt, channel, posts = trial_setup(db, n=n)
    for post in posts:
        db.add(GoldItem(post_id=post.id, data=new_answer(post.id)))
    db.commit()
    return prompt, posts


def gold_run_count(db: Session) -> int:
    db.expire_all()
    return db.scalar(select(func.count()).select_from(GoldRun)) or 0


def test_gold_block_is_only_on_extraction_page(client, db):
    prompt, posts = gold_setup(db)
    other = make_version(db, kind="digest", text="свод")

    page = client.get(f"/prompts/{prompt.id}").text
    other_page = client.get(f"/prompts/{other.id}").text

    assert "Прогон по эталону" in page
    assert f'hx-post="/prompts/{prompt.id}/gold-run"' in page
    assert "paid" in page and "hx-confirm" in page and "3 поста" in page
    assert "Прогон по эталону" not in other_page and "/gold-run" not in other_page


def test_gold_block_empty_gold_shows_hint_instead_of_button(client, db):
    prompt = make_version(db, text="Новая версия промпта")

    page = client.get(f"/prompts/{prompt.id}").text

    assert "Эталон пуст" in page
    assert "/gold-run" not in page


def test_gold_run_saves_run_with_model_and_cost_and_redirects(client, db):
    prompt, posts = gold_setup(db)
    llm = FakeLLM(cost=0.03)
    use_llm(llm)

    response = client.post(f"/prompts/{prompt.id}/gold-run", data={"model_id": ""})

    assert response.status_code == 303 and response.headers["location"] == "/gold"
    assert len(llm.calls) == 1
    assert (llm.calls[0]["purpose"], llm.calls[0]["items"]) == ("extraction_trial", 3)
    assert "model_id" not in llm.calls[0]
    db.expire_all()
    run = db.scalars(select(GoldRun)).one()
    assert run.prompt_id == prompt.id and run.model == "fake-model"
    assert run.items == 3 and run.cost_usd == pytest.approx(0.03)
    # nothing but the run is written: no extractions, forecasts, metric values
    assert counts(db) == (0, 0, 0, 0)


def test_gold_run_htmx_answers_hx_redirect(client, db):
    prompt, posts = gold_setup(db)
    use_llm(FakeLLM())

    response = client.post(
        f"/prompts/{prompt.id}/gold-run", data={"model_id": ""}, headers={"HX-Request": "true"}
    )

    assert response.status_code == 200 and response.headers["HX-Redirect"] == "/gold"
    assert gold_run_count(db) == 1


def test_gold_run_with_model_id_passes_it_to_the_gateway(client, db):
    prompt, posts = gold_setup(db)
    model = second_model(db)
    llm = FakeLLM()
    use_llm(llm)

    response = client.post(f"/prompts/{prompt.id}/gold-run", data={"model_id": str(model.id)})

    assert response.status_code == 303
    assert llm.calls and all(call["model_id"] == model.id for call in llm.calls)


@pytest.mark.parametrize(
    "error, text",
    [
        (BudgetExceeded("limit"), "Месячный лимит расходов на LLM исчерпан."),
        (PeakHoursDeferred("peak"), "Сейчас часы пик"),
        (LLMError("boom"), "Ошибка обращения к LLM: boom"),
    ],
)
def test_gold_run_gateway_error_is_400_and_saves_nothing(client, db, error, text):
    prompt, posts = gold_setup(db)
    use_llm(FakeLLM(error))

    response = client.post(f"/prompts/{prompt.id}/gold-run", data={"model_id": ""})

    assert response.status_code == 400
    assert text in response.text
    assert gold_run_count(db) == 0


def test_gold_run_empty_gold_is_400_without_a_call(client, db):
    prompt = make_version(db, text="Новая версия промпта")
    llm = FakeLLM()
    use_llm(llm)

    response = client.post(f"/prompts/{prompt.id}/gold-run", data={"model_id": ""})

    assert response.status_code == 400
    assert "Эталон пуст" in response.text
    assert llm.calls == [] and gold_run_count(db) == 0


def test_gold_run_bad_model_is_400_without_a_call(client, db):
    prompt, posts = gold_setup(db)
    llm = FakeLLM()
    use_llm(llm)

    for raw, text in [("999999", "не найдена"), ("abc", "Неверная модель")]:
        response = client.post(f"/prompts/{prompt.id}/gold-run", data={"model_id": raw})
        assert response.status_code == 400, raw
        assert text in response.text, raw
    assert llm.calls == [] and gold_run_count(db) == 0


def test_gold_run_rejects_other_kinds_and_unknown_prompts(client, db):
    other = make_version(db, kind="digest", text="свод")
    use_llm(FakeLLM())

    assert client.post(f"/prompts/{other.id}/gold-run", data={}).status_code == 400
    assert client.post("/prompts/999999/gold-run", data={}).status_code == 404
