from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from core.db.models import Channel, Extraction, Forecast, Post, PromptSnapshot
from core.extraction.build import build_prefix, prefix_hash
from core.extraction.run import ExtractionFailed, extract_posts, save_results
from core.forecasts import probability_for
from core.llm_gateway import LLMBadResponse, LLMResult

PROMPT = SimpleNamespace(id=None, text="ПРОМПТ извлечения")
TEXT1 = "Аналитик считает, что нефть подорожает к весне до 100 долларов. Это точно."
TEXT2 = "Сегодня ОПЕК+ обсуждает квоты на добычу нефти."

SCALE = [
    {"level": 6, "hedges": "", "probability": 0.95},
    {"level": 4, "hedges": "", "probability": 0.70},
    {"level": 2, "hedges": "", "probability": 0.30},
]


class FakeLLM:
    """Returns prepared answers one by one; an Exception instance is raised."""

    def __init__(self, *answers, cost=0.01):
        self.answers = list(answers)
        self.cost = cost
        self.calls = []

    def __call__(self, session, **kwargs):
        self.calls.append(kwargs)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return LLMResult(text="", data=answer, cost_usd=self.cost, model="fake-model")


def _posts(db, texts=(TEXT1, TEXT2)):
    channel = Channel(tg_id=7001, username="chan")
    db.add(channel)
    db.flush()
    posts = [
        Post(
            channel_id=channel.id,
            tg_msg_id=i + 1,
            date=datetime(2026, 11, 8, tzinfo=UTC),
            text=text,
        )
        for i, text in enumerate(texts)
    ]
    db.add_all(posts)
    db.flush()
    return posts


def _forecast_claim(quote, cid="c1", confidence=6, deadline="2027-05-31"):
    return {
        "id": cid,
        "kind": "forecast",
        "text": "Нефть подорожает до 100 долларов",
        "quote": quote,
        "confidence": confidence,
        "forecast": {
            "deadline_text": "к весне",
            "deadline": deadline,
            "criterion": "цена Brent выше 100",
        },
    }


def _answer(post, claims=(), skip=False, **extra):
    return {
        "post_id": post.id,
        "skip": skip,
        "summary": "итог",
        "claims": list(claims),
        **extra,
    }


def _set_scale(db):
    from core.db.settings import set_setting

    set_setting(db, "confidence_scale", SCALE)
    db.flush()


def test_probability_for():
    assert probability_for(6, SCALE) == 0.95
    assert probability_for(2, SCALE) == 0.30
    assert probability_for(3, SCALE) is None  # level not in the scale
    assert probability_for(None, SCALE) is None
    assert probability_for(4, []) is None
    assert probability_for(4, None) is None


def test_extract_posts_builds_batch_without_saving(db):
    posts = _posts(db)
    llm = FakeLLM(
        {
            "posts": [
                _answer(posts[0], [_forecast_claim("нефть подорожает к весне до 100 долларов")]),
                _answer(posts[1]),
            ]
        },
        cost=0.01,
    )

    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    assert len(llm.calls) == 1
    call = llm.calls[0]
    assert call["purpose"] == "extraction" and call["priority"] == "daily"
    assert call["items"] == 2
    assert call["system"] == batch.prefix == build_prefix(PROMPT.text, "")
    assert f"=== Пост {posts[0].id} |" in call["user"]
    assert batch.snapshot_hash == prefix_hash(batch.prefix)
    assert batch.model == "fake-model"
    assert batch.cost_usd == pytest.approx(0.01)
    assert [i.post_id for i in batch.items] == [posts[0].id, posts[1].id]
    assert all(i.cost_usd == pytest.approx(0.005) for i in batch.items)
    first = batch.items[0]
    assert first.data["claims"][0]["quote_ok"] is True
    assert first.quote_ok_share == 1.0
    assert batch.items[1].quote_ok_share is None
    # nothing is written
    assert db.scalar(select(func.count()).select_from(Extraction)) == 0
    assert db.scalar(select(func.count()).select_from(PromptSnapshot)) == 0
    assert posts[0].status == "new"


def test_extract_posts_uses_active_prompt(db):
    from core.prompts import sync_prompt_files

    sync_prompt_files(db)
    posts = _posts(db, (TEXT2,))
    llm = FakeLLM({"posts": [_answer(posts[0])]})

    batch = extract_posts(db, posts, "backfill", "extraction", llm=llm)

    assert batch.prompt_id is not None
    assert llm.calls[0]["priority"] == "backfill"
    assert "JSON" in llm.calls[0]["system"]


def test_save_results(db):
    _set_scale(db)
    posts = _posts(db)
    llm = FakeLLM(
        {
            "posts": [
                _answer(posts[0], [_forecast_claim("нефть подорожает к весне до 100 долларов")]),
                _answer(posts[1], skip=True),
            ]
        },
        cost=0.02,
    )
    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    saved = save_results(db, batch)

    assert len(saved) == 2
    snapshot = db.get(PromptSnapshot, batch.snapshot_hash)
    assert snapshot is not None and snapshot.text == batch.prefix
    first = db.scalars(select(Extraction).where(Extraction.post_id == posts[0].id)).one()
    assert first.is_current and first.model == "fake-model"
    assert first.snapshot_hash == batch.snapshot_hash
    assert first.cost_usd == pytest.approx(0.01)
    assert first.quote_ok_share == 1.0
    assert first.data["claims"][0]["quote_ok"] is True
    assert first.data["summary"] == "итог"
    forecast = db.scalars(select(Forecast)).one()
    assert forecast.extraction_id == first.id and forecast.post_id == posts[0].id
    assert forecast.claim_local_id == "c1"
    assert forecast.text == "Нефть подорожает до 100 долларов"
    assert forecast.deadline == date(2027, 5, 31)
    assert forecast.deadline_text == "к весне"
    assert forecast.criterion == "цена Brent выше 100"
    assert forecast.confidence_level == 6
    assert forecast.probability == 0.95
    assert forecast.outcome is None
    db.refresh(posts[0])
    db.refresh(posts[1])
    assert posts[0].status == "done"
    assert posts[1].status == "skipped"
    # the skipped post is stored as an extraction as well
    assert db.scalar(select(func.count()).select_from(Extraction)) == 2


def test_not_found_quote_is_not_a_forecast(db):
    _set_scale(db)
    posts = _posts(db, (TEXT1,))
    answer = {
        "posts": [
            _answer(
                posts[0],
                [
                    _forecast_claim("совершенно другая выдуманная цитата про золото", "c1"),
                    _forecast_claim("нефть подорожает к весне до 100 долларов", "c2", 4),
                    {"id": "c3", "kind": "fact", "text": "Факт", "quote": TEXT1[:20]},
                ],
            )
        ]
    }
    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=FakeLLM(answer))
    save_results(db, batch)

    extraction = db.scalars(select(Extraction)).one()
    claims = {c["id"]: c for c in extraction.data["claims"]}
    assert claims["c1"]["quote_ok"] is False  # kept in data
    assert claims["c2"]["quote_ok"] is True
    assert extraction.quote_ok_share == pytest.approx(2 / 3)
    forecasts = db.scalars(select(Forecast)).all()
    assert [f.claim_local_id for f in forecasts] == ["c2"]
    assert forecasts[0].probability == 0.70


def test_forecast_level_outside_scale_and_no_deadline(db):
    _set_scale(db)
    posts = _posts(db, (TEXT1,))
    claim = _forecast_claim("нефть подорожает к весне до 100 долларов", confidence=3, deadline=None)
    batch = extract_posts(
        db,
        posts,
        "daily",
        "extraction",
        prompt=PROMPT,
        llm=FakeLLM({"posts": [_answer(posts[0], [claim])]}),
    )
    save_results(db, batch)

    forecast = db.scalars(select(Forecast)).one()
    assert forecast.confidence_level == 3
    assert forecast.probability is None
    assert forecast.deadline is None


def test_skip_does_not_create_forecasts(db):
    _set_scale(db)
    posts = _posts(db, (TEXT1,))
    claim = _forecast_claim("нефть подорожает к весне до 100 долларов")
    batch = extract_posts(
        db,
        posts,
        "daily",
        "extraction",
        prompt=PROMPT,
        llm=FakeLLM({"posts": [_answer(posts[0], [claim], skip=True)]}),
    )
    save_results(db, batch)
    assert db.scalar(select(func.count()).select_from(Forecast)) == 0


def test_repeat_makes_new_current_and_keeps_old(db):
    _set_scale(db)
    posts = _posts(db, (TEXT1,))
    quote = "нефть подорожает к весне до 100 долларов"

    def run(confidence):
        claim = _forecast_claim(quote, confidence=confidence)
        llm = FakeLLM({"posts": [_answer(posts[0], [claim])]})
        batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)
        return save_results(db, batch)[0]

    first = run(6)
    second = run(4)

    assert first.id != second.id
    rows = db.scalars(select(Extraction).where(Extraction.post_id == posts[0].id)).all()
    assert len(rows) == 2
    db.refresh(first)
    assert first.is_current is False and second.is_current is True
    # forecasts of the old extraction stay
    by_extraction = {f.extraction_id: f.probability for f in db.scalars(select(Forecast))}
    assert by_extraction == {first.id: 0.95, second.id: 0.70}
    # the same snapshot is stored once
    assert db.scalar(select(func.count()).select_from(PromptSnapshot)) == 1


def test_retry_after_schema_error(db):
    posts = _posts(db)
    bad = {"posts": [_answer(posts[0])]}  # the second post is missing
    good = {"posts": [_answer(posts[0]), _answer(posts[1])]}
    llm = FakeLLM(bad, good, cost=0.01)

    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    assert len(llm.calls) == 2
    assert batch.cost_usd == pytest.approx(0.02)  # both calls are counted
    assert [i.post_id for i in batch.items] == [posts[0].id, posts[1].id]
    assert sum(i.cost_usd for i in batch.items) == pytest.approx(0.02)


def test_retry_after_bad_json_then_success(db):
    posts = _posts(db, (TEXT2,))
    llm = FakeLLM(LLMBadResponse("не JSON"), {"posts": [_answer(posts[0])]})

    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    assert len(llm.calls) == 2
    assert batch.cost_usd == pytest.approx(0.01)


def test_second_schema_error_fails(db):
    posts = _posts(db)
    bad = {"posts": [_answer(posts[0])]}
    llm = FakeLLM(bad, bad)

    with pytest.raises(ExtractionFailed) as exc:
        extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    assert len(llm.calls) == 2
    assert str(posts[1].id) in str(exc.value)
    assert db.scalar(select(func.count()).select_from(Extraction)) == 0


def test_second_bad_json_fails(db):
    posts = _posts(db, (TEXT2,))
    llm = FakeLLM(LLMBadResponse("не JSON"), LLMBadResponse("опять не JSON"))
    with pytest.raises(ExtractionFailed, match="не JSON"):
        extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)
    assert len(llm.calls) == 2


def test_other_gateway_errors_propagate_without_retry(db):
    from core.llm_gateway import BudgetExceeded

    posts = _posts(db, (TEXT2,))
    llm = FakeLLM(BudgetExceeded("лимит"))
    with pytest.raises(BudgetExceeded):
        extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)
    assert len(llm.calls) == 1


# ---- metrics in extraction ----


def _make_metric(db, code="tone_x", status="active", **kw):
    from core.metrics.store import create_metric

    kw.setdefault("name", "Тон")
    kw.setdefault("instruction", "Оцени тон поста")
    kw.setdefault("type", "scale")
    kw.setdefault("params", {"min": 1, "max": 5})
    return create_metric(db, code=code, status=status, **kw)


def _metric_values(db):
    from core.db.models import Metric, MetricValue

    rows = db.execute(
        select(MetricValue, Metric.code).join(Metric, Metric.id == MetricValue.metric_id)
    )
    return {
        (mv.post_id, code): (mv.value, mv.extraction_id, mv.metric_version) for mv, code in rows
    }


def test_active_metric_goes_to_prefix_and_changes_hash(db):
    from core.metrics.store import metrics_block

    posts = _posts(db, (TEXT2,))
    plain = extract_posts(
        db, posts, "daily", "extraction", prompt=PROMPT, llm=FakeLLM({"posts": [_answer(posts[0])]})
    )
    assert plain.metrics == []
    assert plain.prefix == build_prefix(PROMPT.text, "")

    metric = _make_metric(db)
    _make_metric(db, "draft_one", status="draft")  # draft metrics are not requested
    llm = FakeLLM({"posts": [_answer(posts[0])]})
    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    assert batch.metrics == [metric]
    assert batch.prefix == build_prefix(PROMPT.text, metrics_block([metric]))
    assert "### tone_x" in llm.calls[0]["system"]
    assert "draft_one" not in batch.prefix
    assert batch.snapshot_hash != plain.snapshot_hash


def test_metric_enabled_between_batches_applies_to_next_batch(db):
    posts = _posts(db, (TEXT2,))
    metric = _make_metric(db, status="draft")
    first = extract_posts(
        db, posts, "daily", "extraction", prompt=PROMPT, llm=FakeLLM({"posts": [_answer(posts[0])]})
    )
    metric.status = "active"
    db.flush()
    second = extract_posts(
        db, posts, "daily", "extraction", prompt=PROMPT, llm=FakeLLM({"posts": [_answer(posts[0])]})
    )

    assert first.metrics == [] and "tone_x" not in first.prefix
    assert second.metrics == [metric] and "tone_x" in second.prefix


def test_metric_scope_by_channel(db):
    posts = _posts(db, (TEXT2,))
    _make_metric(db, applies_to={"channel_ids": [posts[0].channel_id + 1000]})
    batch = extract_posts(
        db, posts, "daily", "extraction", prompt=PROMPT, llm=FakeLLM({"posts": [_answer(posts[0])]})
    )
    assert batch.metrics == [] and batch.prefix == build_prefix(PROMPT.text, "")


def test_save_results_saves_valid_metric_values_only(db, caplog):
    posts = _posts(db)
    metric = _make_metric(db)
    _make_metric(db, "bool_y", type="boolean", params={}, instruction="Есть ли цифры?")
    llm = FakeLLM(
        {
            "posts": [
                _answer(posts[0], metrics={"tone_x": 4, "bool_y": True, "alien": 1}),
                _answer(posts[1], metrics={"tone_x": 99, "bool_y": "yes"}),
            ]
        }
    )
    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    with caplog.at_level("WARNING"):
        saved = save_results(db, batch)

    assert _metric_values(db) == {
        (posts[0].id, "tone_x"): (4, saved[0].id, metric.version),
        (posts[0].id, "bool_y"): (True, saved[0].id, 1),
    }
    # the raw answer stays in extractions.data as is
    assert saved[0].data["metrics"] == {"tone_x": 4, "bool_y": True, "alien": 1}
    assert saved[1].data["metrics"] == {"tone_x": 99, "bool_y": "yes"}
    assert "alien" in caplog.text


def test_metric_code_not_requested_is_dropped_even_if_active_later(db):
    posts = _posts(db, (TEXT2,))
    _make_metric(db, "tone_x")
    llm = FakeLLM({"posts": [_answer(posts[0], metrics={"tone_x": 3, "late_z": 2})]})
    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)
    _make_metric(db, "late_z")  # activated after the prefix was built

    save_results(db, batch)

    assert set(code for (_, code) in _metric_values(db)) == {"tone_x"}


def test_no_metrics_in_batch_ignores_metrics_in_answer(db):
    posts = _posts(db, (TEXT2,))
    llm = FakeLLM({"posts": [_answer(posts[0], metrics={"tone_x": 3})]})
    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)
    _make_metric(db)  # exists, but was not requested in this batch

    save_results(db, batch)

    assert _metric_values(db) == {}


def test_explicit_metrics_block_is_used_as_is_without_saving_values(db):
    posts = _posts(db, (TEXT2,))
    _make_metric(db)
    llm = FakeLLM({"posts": [_answer(posts[0], metrics={"tone_x": 3})]})
    batch = extract_posts(
        db, posts, "daily", "extraction", prompt=PROMPT, llm=llm, metrics_block="## X"
    )

    assert batch.prefix == build_prefix(PROMPT.text, "## X")
    assert batch.metrics == []
    save_results(db, batch)
    assert _metric_values(db) == {}


def test_missing_or_empty_metrics_in_answer_is_fine(db):
    posts = _posts(db)
    _make_metric(db)
    llm = FakeLLM({"posts": [_answer(posts[0]), _answer(posts[1], metrics=None)]})
    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    save_results(db, batch)

    assert _metric_values(db) == {}


def test_skipped_post_saves_no_metric_values(db):
    posts = _posts(db, (TEXT2,))
    _make_metric(db)
    llm = FakeLLM({"posts": [_answer(posts[0], skip=True, metrics={"tone_x": 3})]})
    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    save_results(db, batch)

    assert _metric_values(db) == {}


def test_reextract_upserts_metric_value(db):
    posts = _posts(db, (TEXT2,))
    _make_metric(db)

    def run(value):
        llm = FakeLLM({"posts": [_answer(posts[0], metrics={"tone_x": value})]})
        batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)
        return save_results(db, batch)[0]

    run(2)
    second = run(5)

    assert _metric_values(db) == {(posts[0].id, "tone_x"): (5, second.id, 1)}
