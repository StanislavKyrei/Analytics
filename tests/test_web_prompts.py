import re
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import (
    Channel,
    Extraction,
    Forecast,
    MetricValue,
    Post,
    Prompt,
    PromptSnapshot,
)
from core.llm_gateway import BudgetExceeded, LLMError, LLMResult, PeakHoursDeferred
from core.prompts import activate, create_version, save_snapshot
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
    assert len(KIND_LABELS) == 6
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

POST_RE = re.compile(r"=== Пост (\d+) \|")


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


def test_prompt_page_has_trial_form_only_for_extraction(client, db):
    prompt, channel, posts = trial_setup(db)
    other = make_version(db, kind="digest", text="свод")

    page = client.get(f"/prompts/{prompt.id}").text

    assert f'hx-post="/prompts/{prompt.id}/trial"' in page
    assert f'hx-get="/prompts/{prompt.id}/trial/estimate"' in page
    assert "Канал проб" in page and "3 поста" in page
    assert "Пробный прогон" not in client.get(f"/prompts/{other.id}").text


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
    bad = {"posts": []}  # the model forgot all posts: both attempts fail
    llm = FakeLLM(bad, bad)  # the first batch (the 8 newest posts) fails twice
    use_llm(llm)

    response = run_trial(client, prompt, channel)

    assert response.status_code == 200
    html = response.text
    assert html.count("Модель ответила неверно") == 8
    assert html.count("НОВЫЙ итог") == 2  # the second batch went through
    assert "постов: 10" in html


@pytest.mark.parametrize(
    "error, text",
    [
        (BudgetExceeded("limit"), "Месячный лимит расходов на DeepSeek исчерпан."),
        (PeakHoursDeferred("peak"), "Сейчас часы пик"),
        (LLMError("boom"), "Ошибка обращения к DeepSeek: boom"),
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
    assert "Месячный лимит расходов на DeepSeek исчерпан." in html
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
