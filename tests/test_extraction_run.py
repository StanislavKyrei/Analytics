from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from core.db.models import Channel, Extraction, Forecast, Post, PromptSnapshot
from core.extraction.build import build_prefix, prefix_hash
from core.extraction.run import ExtractionFailed, extract_posts, save_results
from core.forecasts import probability_for
from core.llm_gateway import LLMBadResponse, LLMResult
from core.questions.store import create_question, link_forecast, set_question_outcome
from core.topics import DEFAULT_TOPICS

PROMPT = SimpleNamespace(id=None, text="ПРОМПТ извлечения", version=2)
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
    assert call["system"] == batch.prefix == build_prefix(PROMPT.text, "", DEFAULT_TOPICS, 2)
    assert f'{{"id": {posts[0].id}, "date"' in call["user"]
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


def test_forecast_keeps_condition_and_hedge(db):
    _set_scale(db)
    posts = _posts(db, (TEXT1,))
    claim = _forecast_claim("нефть подорожает к весне до 100 долларов")
    claim["hedge"] = "скорее всего"
    claim["forecast"]["condition"] = "если ОПЕК+ сократит добычу"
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
    assert forecast.condition == "если ОПЕК+ сократит добычу"
    assert forecast.hedge == "скорее всего"


@pytest.mark.parametrize("empty", [None, "", "  "])
def test_forecast_without_condition_and_hedge_is_null(db, empty):
    _set_scale(db)
    posts = _posts(db, (TEXT1,))
    claim = _forecast_claim("нефть подорожает к весне до 100 долларов")
    if empty is not None:
        claim["hedge"] = empty
        claim["forecast"]["condition"] = empty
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
    assert forecast.condition is None
    assert forecast.hedge is None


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


def test_missing_post_is_asked_again_in_a_separate_batch(db):
    posts = _posts(db, (TEXT1, TEXT2, "Третий пост про золото."))
    first = {"posts": [_answer(posts[0])]}  # posts 1 and 2 are missing
    second = {"posts": [_answer(posts[2]), _answer(posts[1])]}
    llm = FakeLLM(first, second, cost=0.01)

    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    assert len(llm.calls) == 2
    assert llm.calls[0]["items"] == 3
    assert llm.calls[1]["items"] == 2
    assert f'{{"id": {posts[0].id}, "date"' not in llm.calls[1]["user"]
    assert f'{{"id": {posts[1].id}, "date"' in llm.calls[1]["user"]
    assert f'{{"id": {posts[2].id}, "date"' in llm.calls[1]["user"]
    assert batch.failed == {}
    assert batch.cost_usd == pytest.approx(0.02)  # both calls are counted
    # items follow the order of the posts, not of the answers
    assert [i.post_id for i in batch.items] == [p.id for p in posts]
    assert sum(i.cost_usd for i in batch.items) == pytest.approx(0.02)


def test_one_bad_element_does_not_fail_the_batch(db):
    posts = _posts(db, tuple(f"Пост номер {i}" for i in range(8)))
    answers = [_answer(post) for post in posts]
    answers[3]["claims"] = [{"id": "c1", "kind": "claim", "text": "x"}]  # dropped softly
    answers[5]["topics"] = ["cats"]
    llm = FakeLLM({"posts": answers})

    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    assert len(llm.calls) == 1  # no retry
    assert len(batch.items) == 8 and batch.failed == {}
    assert "warnings" in batch.items[3].data and "warnings" in batch.items[5].data
    assert "warnings" not in batch.items[0].data


def test_post_missing_twice_is_failed_others_done(db):
    posts = _posts(db, (TEXT1, TEXT2, "Третий пост."))
    first = {"posts": [_answer(posts[0])]}
    second = {"posts": [_answer(posts[2])]}  # post 1 is still missing
    llm = FakeLLM(first, second)

    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)
    save_results(db, batch)

    assert len(llm.calls) == 2
    assert batch.failed == {posts[1].id: "Модель не вернула результат по посту"}
    for post in posts:
        db.refresh(post)
    assert [p.status for p in posts] == ["done", "error", "done"]
    assert posts[1].error == "Модель не вернула результат по посту"
    assert posts[0].error is None and posts[2].error is None
    assert db.scalar(select(func.count()).select_from(Extraction)) == 2


def test_both_posts_missing_in_both_answers_are_errors(db):
    posts = _posts(db, (TEXT1, TEXT2, "Третий пост."))
    llm = FakeLLM({"posts": [_answer(posts[0])]}, {"posts": []})

    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)
    save_results(db, batch)

    assert len(llm.calls) == 2
    assert set(batch.failed) == {posts[1].id, posts[2].id}
    for post in posts:
        db.refresh(post)
    assert [p.status for p in posts] == ["done", "error", "error"]
    assert {posts[1].error, posts[2].error} == {"Модель не вернула результат по посту"}


def test_retry_that_answers_unusably_marks_missing_failed(db):
    posts = _posts(db)
    llm = FakeLLM({"posts": [_answer(posts[0])]}, LLMBadResponse("не JSON"))

    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    assert len(llm.calls) == 2  # one retry only
    assert [i.post_id for i in batch.items] == [posts[0].id]
    assert list(batch.failed) == [posts[1].id]


def test_extra_post_in_answer_is_ignored(db):
    posts = _posts(db, (TEXT2,))
    extra = _answer(posts[0])
    extra["post_id"] = posts[0].id + 1000
    llm = FakeLLM({"posts": [_answer(posts[0]), extra]})

    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    assert len(llm.calls) == 1
    assert [i.post_id for i in batch.items] == [posts[0].id]
    assert batch.failed == {}


def test_warnings_are_saved_in_extraction_data(db):
    posts = _posts(db, (TEXT2,))
    answer = _answer(posts[0], countries=["uk", "Britain"], topics=["cats"])
    batch = extract_posts(
        db, posts, "daily", "extraction", prompt=PROMPT, llm=FakeLLM({"posts": [answer]})
    )
    save_results(db, batch)

    extraction = db.scalars(select(Extraction)).one()
    assert extraction.data["countries"] == ["GB"]
    assert extraction.data["warnings"] == [
        'страна "Britain" — неверный код, отброшена',
        'тема "cats" не из списка — отброшена',
    ]


def test_save_results_clears_error_of_done_post(db):
    posts = _posts(db, (TEXT2,))
    posts[0].status = "error"
    posts[0].error = "старая причина"
    db.flush()
    batch = extract_posts(
        db, posts, "daily", "extraction", prompt=PROMPT, llm=FakeLLM({"posts": [_answer(posts[0])]})
    )
    save_results(db, batch)
    db.refresh(posts[0])
    assert posts[0].status == "done" and posts[0].error is None


def test_save_results_clears_error_of_skipped_post(db):
    posts = _posts(db, (TEXT2,))
    posts[0].error = "старая причина"
    db.flush()
    llm = FakeLLM({"posts": [_answer(posts[0], skip=True)]})
    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)
    save_results(db, batch)
    db.refresh(posts[0])
    assert posts[0].status == "skipped" and posts[0].error is None


def test_retry_after_bad_json_then_success(db):
    posts = _posts(db, (TEXT2,))
    llm = FakeLLM(LLMBadResponse("не JSON"), {"posts": [_answer(posts[0])]})

    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    assert len(llm.calls) == 2
    assert batch.cost_usd == pytest.approx(0.01)


def test_wrong_structure_twice_fails(db):
    posts = _posts(db)
    bad = {"items": []}
    llm = FakeLLM(bad, bad)

    with pytest.raises(ExtractionFailed, match="posts"):
        extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    assert len(llm.calls) == 2
    assert db.scalar(select(func.count()).select_from(Extraction)) == 0


def test_wrong_structure_then_good_answer(db):
    posts = _posts(db, (TEXT2,))
    llm = FakeLLM([], {"posts": [_answer(posts[0])]})
    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)
    assert len(llm.calls) == 2 and len(batch.items) == 1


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
    assert plain.prefix == build_prefix(PROMPT.text, "", DEFAULT_TOPICS, 2)

    metric = _make_metric(db)
    _make_metric(db, "draft_one", status="draft")  # draft metrics are not requested
    llm = FakeLLM({"posts": [_answer(posts[0])]})
    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    assert batch.metrics == [metric]
    assert batch.prefix == build_prefix(PROMPT.text, metrics_block([metric]), DEFAULT_TOPICS, 2)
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
    assert batch.metrics == [] and batch.prefix == build_prefix(PROMPT.text, "", DEFAULT_TOPICS, 2)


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

    assert batch.prefix == build_prefix(PROMPT.text, "## X", DEFAULT_TOPICS, 2)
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


QUOTE = "нефть подорожает к весне до 100 долларов"


def _reextract(db, posts, claims):
    llm = FakeLLM({"posts": [_answer(posts[0], claims)]})
    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)
    return save_results(db, batch)[0]


def test_reextract_carries_outcome_to_same_forecast(db):
    _set_scale(db)
    posts = _posts(db, (TEXT1,))
    first = _reextract(db, posts, [_forecast_claim(QUOTE)])
    old = db.scalars(select(Forecast).where(Forecast.extraction_id == first.id)).one()
    old.outcome = "yes"
    old.resolved_at = datetime(2026, 11, 1, 9, tzinfo=UTC)
    db.flush()

    claim = _forecast_claim(QUOTE)
    claim["text"] = "«НЕФТЬ» подорожает до 100 долларов"  # other quotes and case
    second = _reextract(db, posts, [claim])

    new = db.scalars(select(Forecast).where(Forecast.extraction_id == second.id)).one()
    db.refresh(old)
    assert new.outcome == "yes" and new.resolved_at == datetime(2026, 11, 1, 9, tzinfo=UTC)
    assert old.outcome is None and old.resolved_at is None
    assert (
        db.scalar(select(func.count()).select_from(Forecast).where(Forecast.outcome == "yes")) == 1
    )


def test_reextract_carries_question_and_polarity(db):
    _set_scale(db)
    posts = _posts(db, (TEXT1,))
    first = _reextract(db, posts, [_forecast_claim(QUOTE)])
    old = db.scalars(select(Forecast).where(Forecast.extraction_id == first.id)).one()
    question = create_question(db, "Подорожает ли нефть до 100 долларов к весне")
    link_forecast(db, old, question, "opposite")  # a question but no outcome

    second = _reextract(db, posts, [_forecast_claim(QUOTE)])

    new = db.scalars(select(Forecast).where(Forecast.extraction_id == second.id)).one()
    db.refresh(old)
    assert (new.question_id, new.polarity, new.outcome) == (question.id, "opposite", None)
    assert (old.question_id, old.polarity) == (None, None)


def test_reextract_carries_question_together_with_outcome(db):
    _set_scale(db)
    posts = _posts(db, (TEXT1,))
    first = _reextract(db, posts, [_forecast_claim(QUOTE)])
    old = db.scalars(select(Forecast).where(Forecast.extraction_id == first.id)).one()
    question = create_question(db, "Подорожает ли нефть до 100 долларов к весне")
    link_forecast(db, old, question, "opposite")
    set_question_outcome(db, question, "yes")  # the opposite forecast gets "no"

    second = _reextract(db, posts, [_forecast_claim(QUOTE)])

    new = db.scalars(select(Forecast).where(Forecast.extraction_id == second.id)).one()
    db.refresh(old)
    db.refresh(question)
    assert (new.question_id, new.polarity, new.outcome) == (question.id, "opposite", "no")
    assert (old.question_id, old.polarity, old.outcome) == (None, None, None)
    assert question.outcome == "yes"


def test_reextract_keeps_outcome_on_old_when_text_differs(db):
    _set_scale(db)
    posts = _posts(db, (TEXT1,))
    first = _reextract(db, posts, [_forecast_claim(QUOTE)])
    old = db.scalars(select(Forecast).where(Forecast.extraction_id == first.id)).one()
    old.outcome = "no"
    db.flush()

    claim = _forecast_claim(QUOTE)
    claim["text"] = "Золото упадёт ниже 2000 долларов к лету"
    second = _reextract(db, posts, [claim])

    new = db.scalars(select(Forecast).where(Forecast.extraction_id == second.id)).one()
    db.refresh(old)
    assert new.outcome is None and old.outcome == "no"


def test_repeated_saves_move_outcome_along_without_duplicates(db):
    _set_scale(db)
    posts = _posts(db, (TEXT1,))
    first = _reextract(db, posts, [_forecast_claim(QUOTE)])
    first_forecast = db.scalars(select(Forecast).where(Forecast.extraction_id == first.id)).one()
    first_forecast.outcome = "yes"
    first_forecast.resolved_at = datetime(2026, 11, 1, tzinfo=UTC)
    db.flush()

    for _ in range(3):
        last = _reextract(db, posts, [_forecast_claim(QUOTE)])

    resolved = db.scalars(select(Forecast).where(Forecast.outcome.is_not(None))).all()
    assert [f.extraction_id for f in resolved] == [last.id]
    assert resolved[0].resolved_at == datetime(2026, 11, 1, tzinfo=UTC)


def test_extract_posts_reads_topics_setting(db):
    from core.db.settings import set_setting

    custom = [
        {"code": "politics", "title": "Политика", "hint": ""},
        {"code": "ai_tech", "title": "ИИ", "hint": ""},
    ]
    set_setting(db, "topics", custom)
    db.flush()
    posts = _posts(db, (TEXT2,))
    llm = FakeLLM({"posts": [_answer(posts[0], topics=["ai_tech", "war_security"])]})

    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    assert batch.prefix == build_prefix(PROMPT.text, "", custom, 2)
    assert "war_security" not in batch.prefix
    assert batch.snapshot_hash == prefix_hash(build_prefix(PROMPT.text, "", custom, 2))
    assert batch.items[0].data["topics"] == ["ai_tech"]
    assert batch.items[0].data["warnings"] == ['тема "war_security" не из списка — отброшена']


def test_extract_posts_default_topics_hash_for_v2(db):
    posts = _posts(db, (TEXT2,))
    llm = FakeLLM({"posts": [_answer(posts[0])]})

    batch = extract_posts(db, posts, "daily", "extraction", prompt=PROMPT, llm=llm)

    assert batch.prefix == build_prefix(PROMPT.text, "", DEFAULT_TOPICS, 2)
