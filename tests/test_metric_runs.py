import re
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import Channel, Extraction, MetricRun, MetricValue, Post, Prompt
from core.llm_gateway import (
    BudgetExceeded,
    LLMAuthError,
    LLMBadResponse,
    LLMError,
    LLMRejected,
    LLMResult,
    PeakHoursDeferred,
)
from core.metrics.only import METRIC_ONLY_BATCH
from core.metrics.runs import applicable_channel_ids, count_pending, create_run, metric_runs_step
from core.metrics.store import create_metric, set_status, update_metric
from core.prompts import save_snapshot
from worker import main as worker_main

BASE = datetime(2026, 11, 1, tzinfo=UTC)
_POST_RE = re.compile(r'\{"id": (\d+), "date"')  # posts go to the model as a JSON array


class FakeLLM:
    """Gives value 3 to every post of the call except `skip_ids`; `script` items go first."""

    def __init__(self, *script, skip_ids=(), cost=0.002):
        self.script = list(script)
        self.skip_ids = set(skip_ids)
        self.cost = cost
        self.calls: list[dict] = []

    def __call__(self, session, **kwargs):
        ids = [int(i) for i in _POST_RE.findall(kwargs["user"])]
        self.calls.append({"ids": ids, **kwargs})
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, Exception):
                raise item
        values = {str(i): 3 for i in ids if i not in self.skip_ids}
        return LLMResult(text="", data={"values": values}, cost_usd=self.cost, model="fake")


@pytest.fixture(autouse=True)
def _metric_only_prompt(db):

    db.add(Prompt(kind="metric_only", version=9001, text="ПРОМПТ метрики", is_active=True))
    db.flush()


def _metric(db, code="tone_x", status="active"):
    return create_metric(
        db,
        code=code,
        name="Тон",
        instruction="Оцени тон",
        type="scale",
        params={"min": 1, "max": 5},
        status=status,
    )


def _channel(db, tg_id, status="active"):
    channel = Channel(tg_id=tg_id, username=f"ch{tg_id}", status=status)
    db.add(channel)
    db.flush()
    return channel


def _posts(db, channel, n, status="done", extraction=True, day=0, start=1):
    snapshot = save_snapshot(db, "prefix", None)
    db.flush()
    posts = []
    for i in range(start, start + n):
        post = Post(
            channel_id=channel.id,
            tg_msg_id=i,
            date=BASE + timedelta(days=day, minutes=i),
            text=f"Текст {i}",
            status=status,
        )
        db.add(post)
        db.flush()
        if extraction:
            db.add(
                Extraction(
                    post_id=post.id, snapshot_hash=snapshot, model="m", data={}, is_current=True
                )
            )
        posts.append(post)
    db.flush()
    return posts


def _values(db, metric):
    return db.scalars(select(MetricValue).where(MetricValue.metric_id == metric.id)).all()


# --- create_run ------------------------------------------------------------------------------


def test_create_run_counts_posts_without_value_of_this_version(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    posts = _posts(db, ch, 5)
    _posts(db, ch, 1, status="new", start=50)  # not processed yet
    _posts(db, ch, 1, extraction=False, start=60)  # no extraction
    db.add(MetricValue(post_id=posts[0].id, metric_id=metric.id, metric_version=1, value=2))
    db.flush()

    run = create_run(db, metric, [ch.id], None)

    assert (run.status, run.total, run.done, run.metric_version) == ("pending", 4, 0, 1)
    assert run.channel_ids == [ch.id]

    update_metric(db, metric, instruction="Новая инструкция")  # version 2: no values yet
    assert create_run(db, metric, [ch.id], None).total == 5


def test_create_run_old_extractions_and_since(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    old = _posts(db, ch, 2, day=-10)
    _posts(db, ch, 3, day=1, start=10)
    for ex in db.scalars(select(Extraction).where(Extraction.post_id == old[1].id)):
        ex.is_current = False  # no current extraction -> not counted
    db.flush()

    assert create_run(db, metric, [ch.id], None).total == 4
    assert create_run(db, metric, [ch.id], date(2026, 11, 1)).total == 3


def test_create_run_empty_channels_means_all_not_rejected(db):
    metric = _metric(db)
    a, b = _channel(db, 1), _channel(db, 2)
    rejected = _channel(db, 3, status="rejected")
    _posts(db, a, 2)
    _posts(db, b, 3)
    _posts(db, rejected, 4)

    assert create_run(db, metric, [], None).total == 5
    assert create_run(db, metric, [b.id, b.id], None).channel_ids == [b.id]


@pytest.mark.parametrize("status", ["paused", "archived"])
def test_create_run_skips_idle_channels_even_when_chosen(db, status):
    metric = _metric(db)
    live = _channel(db, 1)
    idle = _channel(db, 2, status=status)
    _posts(db, live, 2)
    _posts(db, idle, 3)

    assert create_run(db, metric, [], None).total == 2
    assert count_pending(db, metric, [idle.id], None) == 0
    assert create_run(db, metric, [live.id, idle.id], None).total == 2


@pytest.mark.parametrize("status", ["paused", "archived"])
def test_run_skips_channel_idled_after_it_was_created(db, status):
    metric = _metric(db)
    live = _channel(db, 1)
    later = _channel(db, 2)
    live_posts = _posts(db, live, 2)
    _posts(db, later, 3, start=10)
    run = create_run(db, metric, [], None)
    assert run.total == 5
    later.status = status
    db.commit()
    llm = FakeLLM()

    assert metric_runs_step(db, 10, llm=llm) == 2

    assert {i for call in llm.calls for i in call["ids"]} == {p.id for p in live_posts}
    db.refresh(run)
    assert (run.status, run.done) == ("done", 2)


def test_create_run_validation(db):
    ch = _channel(db, 1)
    with pytest.raises(ValueError, match="включённую"):
        create_run(db, _metric(db, status="draft"), [], None)
    with pytest.raises(ValueError, match="Каналы не найдены"):
        create_run(db, _metric(db, code="other_m"), [ch.id, 987654], None)


# --- metric_runs_step ------------------------------------------------------------------------


def test_progress_batches_newest_first_and_done(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    posts = _posts(db, ch, 25)
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    llm = FakeLLM()

    processed = metric_runs_step(db, 1, llm=llm)

    assert processed == METRIC_ONLY_BATCH
    db.refresh(run)
    assert (run.status, run.done, run.total) == ("running", 20, 25)
    assert run.cost_usd == pytest.approx(0.002)
    assert llm.calls[0]["priority"] == "backfill" and llm.calls[0]["purpose"] == "metric_run"
    assert llm.calls[0]["ids"] == [p.id for p in reversed(posts)][:20]  # newest first
    assert all(v.extraction_id is None and v.metric_version == 1 for v in _values(db, metric))

    assert metric_runs_step(db, 10, llm=llm) == 5
    db.refresh(run)
    assert (run.status, run.done, run.total) == ("done", 25, 25)
    assert run.cost_usd == pytest.approx(0.004)
    assert len(_values(db, metric)) == 25
    assert len(llm.calls) == 2  # the end was found without a third call


def test_nothing_to_compute_finishes_run(db):
    metric = _metric(db)
    run = create_run(db, metric, [], None)
    db.commit()
    llm = FakeLLM()

    assert metric_runs_step(db, 10, llm=llm) == 0

    db.refresh(run)
    assert run.status == "done" and llm.calls == []


def test_continues_after_restart_with_new_session(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    _posts(db, ch, 45)
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    metric_runs_step(db, 1, llm=FakeLLM())
    run_id = run.id

    llm = FakeLLM()
    with Session(db.get_bind(), join_transaction_mode="create_savepoint") as fresh:
        assert fresh.get(MetricRun, run_id).status == "running"
        assert metric_runs_step(fresh, 10, llm=llm) == 25

    db.refresh(run)
    assert (run.status, run.done) == ("done", 45)
    # the second session did not send posts that already had values
    seen = [i for call in llm.calls for i in call["ids"]]
    assert len(seen) == len(set(seen)) == 25


def test_max_batches_is_shared_between_runs(db):
    m1, m2 = _metric(db), _metric(db, code="tone_y")
    ch = _channel(db, 1)
    _posts(db, ch, 60)
    r1 = create_run(db, m1, [ch.id], None)
    r2 = create_run(db, m2, [ch.id], None)
    db.commit()
    llm = FakeLLM()

    assert metric_runs_step(db, 4, llm=llm) == 80  # 3 batches of run 1, then 1 of run 2
    db.refresh(r1)
    db.refresh(r2)
    assert (r1.status, r1.done) == ("done", 60)
    assert (r2.status, r2.done) == ("running", 20)


def test_stopped_run_is_skipped_and_stop_between_batches(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    _posts(db, ch, 45)
    stopped = create_run(db, metric, [ch.id], None)
    stopped.status = "stopped"
    db.commit()
    llm = FakeLLM()

    assert metric_runs_step(db, 10, llm=llm) == 0
    assert llm.calls == [] and db.get(MetricRun, stopped.id).status == "stopped"

    # admin stops the run while the step works: the loop ends after the current batch
    run = create_run(db, metric, [ch.id], None)
    db.commit()

    class StoppingLLM(FakeLLM):
        def __call__(self, session, **kwargs):
            result = super().__call__(session, **kwargs)
            session.get(MetricRun, run.id).status = "stopped"  # as the admin does in 6.6
            session.commit()
            return result

    llm = StoppingLLM()
    metric_runs_step(db, 10, llm=llm)

    assert len(llm.calls) == 1
    db.refresh(run)
    assert run.status == "stopped"
    assert run.done == 20  # the batch that was already paid for is saved


@pytest.mark.parametrize("error", [PeakHoursDeferred("peak"), BudgetExceeded("limit")])
def test_peak_and_budget_wait_for_next_tick(db, error):
    metric = _metric(db)
    ch = _channel(db, 1)
    _posts(db, ch, 30)
    run = create_run(db, metric, [ch.id], None)
    db.commit()

    assert metric_runs_step(db, 10, llm=FakeLLM(error)) == 0
    db.refresh(run)
    assert (run.status, run.done) == ("running", 0)
    assert _values(db, metric) == []

    # the next tick continues
    assert metric_runs_step(db, 10, llm=FakeLLM()) == 30
    db.refresh(run)
    assert (run.status, run.done) == ("done", 30)


def test_auth_error_propagates_and_run_stays_running(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    _posts(db, ch, 5)
    run = create_run(db, metric, [ch.id], None)
    db.commit()

    with pytest.raises(LLMAuthError):
        metric_runs_step(db, 10, llm=FakeLLM(LLMAuthError("Ключ DeepSeek не принят (HTTP 401)")))

    db.refresh(run)
    assert run.status == "running" and run.done == 0 and run.cost_usd == 0
    assert _values(db, metric) == []


def test_llm_error_stops_step_but_run_stays_running(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    _posts(db, ch, 5)
    run = create_run(db, metric, [ch.id], None)
    db.commit()

    assert metric_runs_step(db, 10, llm=FakeLLM(LLMError("boom"))) == 0

    db.refresh(run)
    assert run.status == "running" and run.cost_usd == 0 and run.done == 0


def test_bad_response_is_retried_once_and_then_the_batch_succeeds(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    _posts(db, ch, 5)
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    llm = FakeLLM(LLMBadResponse("bad"))

    assert metric_runs_step(db, 10, llm=llm) == 5

    db.refresh(run)
    assert (run.status, run.done, run.values_saved) == ("done", 5, 5)
    assert len(llm.calls) == 2 and llm.calls[0]["ids"] == llm.calls[1]["ids"]


def test_two_bad_responses_skip_the_batch_and_cursor_moves_on(db, caplog):
    metric = _metric(db)
    ch = _channel(db, 1)
    posts = _posts(db, ch, 5)
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    llm = FakeLLM(LLMBadResponse("bad"), LLMBadResponse("bad again"))

    with caplog.at_level("WARNING"):
        assert metric_runs_step(db, 10, llm=llm) == 0

    db.refresh(run)
    assert (run.status, run.done, run.values_saved) == ("done", 5, 0)
    assert run.cursor_post_id == posts[0].id  # the oldest post of the batch, as for a rejection
    assert _values(db, metric) == []
    assert len(llm.calls) == 2  # one retry, no more
    assert any("bad response" in r.getMessage() for r in caplog.records)

    again = FakeLLM()
    metric_runs_step(db, 10, llm=again)
    assert again.calls == []  # the skipped batch is not sent again by a later step


def test_two_bad_responses_in_the_middle_of_a_split_keep_other_parts(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    posts = _posts(db, ch, 4)
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    # Call 1 (all four) is rejected; the first half succeeds; the second half is bad twice.
    llm = FakeLLM(LLMRejected("400"), None, LLMBadResponse("a"), LLMBadResponse("b"))

    assert metric_runs_step(db, 10, llm=llm) == 2

    db.refresh(run)
    assert (run.status, run.done, run.values_saved) == ("done", 4, 2)
    assert len(_values(db, metric)) == 2
    assert {v.post_id for v in _values(db, metric)} <= {p.id for p in posts}


def test_batch_without_values_does_not_finish_run_cursor_goes_on(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    posts = _posts(db, ch, 3)
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    llm = FakeLLM(skip_ids={p.id for p in posts})

    assert metric_runs_step(db, 10, llm=llm) == 0

    db.refresh(run)
    assert (run.status, run.done, run.total, run.values_saved) == ("done", 3, 3, 0)
    assert len(llm.calls) == 1  # no endless loop: the cursor moved past the posts
    assert (run.cursor_post_id, run.cursor_date) == (posts[0].id, posts[0].date)  # the oldest

    # a later tick does not send them again
    assert metric_runs_step(db, 10, llm=llm) == 0
    assert len(llm.calls) == 1


def test_empty_answer_of_a_batch_does_not_stop_the_run(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    posts = _posts(db, ch, 45)
    newest = {p.id for p in posts[-20:]}  # the whole first batch gets no value
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    llm = FakeLLM(skip_ids=newest)

    assert metric_runs_step(db, 10, llm=llm) == 25

    db.refresh(run)
    assert (run.status, run.done, run.values_saved) == ("done", 45, 25)
    assert len(llm.calls) == 3


def test_one_value_out_of_sixty_posts_all_sent_once(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    posts = _posts(db, ch, 60)
    lucky = posts[30]
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    llm = FakeLLM(skip_ids={p.id for p in posts} - {lucky.id})

    assert metric_runs_step(db, 10, llm=llm) == 1

    db.refresh(run)
    assert (run.status, run.done, run.total, run.values_saved) == ("done", 60, 60, 1)
    assert [len(c["ids"]) for c in llm.calls] == [20, 20, 20]
    seen = [i for call in llm.calls for i in call["ids"]]
    assert len(seen) == len(set(seen)) == 60  # no post was sent twice
    assert {v.post_id for v in _values(db, metric)} == {lucky.id}


def test_cursor_is_updated_after_every_batch(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    posts = _posts(db, ch, 45)
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    newest_first = list(reversed(posts))

    metric_runs_step(db, 1, llm=FakeLLM())
    db.refresh(run)
    assert (run.cursor_date, run.cursor_post_id) == (newest_first[19].date, newest_first[19].id)
    assert (run.done, run.values_saved) == (20, 20)

    metric_runs_step(db, 1, llm=FakeLLM())
    db.refresh(run)
    assert (run.cursor_date, run.cursor_post_id) == (newest_first[39].date, newest_first[39].id)
    assert (run.done, run.values_saved, run.status) == (40, 40, "running")


def test_cursor_orders_by_date_then_id(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    same = BASE + timedelta(days=3)
    snapshot = save_snapshot(db, "prefix", None)
    db.flush()
    posts = []
    for i in range(1, 31):  # all with the same date: the order is decided by id
        post = Post(channel_id=ch.id, tg_msg_id=i, date=same, text=f"T{i}", status="done")
        db.add(post)
        db.flush()
        db.add(
            Extraction(post_id=post.id, snapshot_hash=snapshot, model="m", data={}, is_current=True)
        )
        posts.append(post)
    db.flush()
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    llm = FakeLLM(
        skip_ids={p.id for p in posts}
    )  # no values: only the cursor protects from repeats

    metric_runs_step(db, 10, llm=llm)

    assert [c["ids"] for c in llm.calls] == [
        [p.id for p in reversed(posts)][:20],
        [p.id for p in reversed(posts)][20:],
    ]
    assert db.get(MetricRun, run.id).done == 30


def test_disabled_metric_pauses_run(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    _posts(db, ch, 3)
    run = create_run(db, metric, [ch.id], None)
    set_status(db, metric, "off")
    db.commit()
    llm = FakeLLM()

    assert metric_runs_step(db, 10, llm=llm) == 0
    assert llm.calls == [] and db.get(MetricRun, run.id).status == "pending"

    set_status(db, metric, "active")
    db.commit()
    assert metric_runs_step(db, 10, llm=llm) == 3
    assert db.get(MetricRun, run.id).status == "done"


def test_run_of_outdated_metric_version_is_stopped(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    _posts(db, ch, 3)
    run = create_run(db, metric, [ch.id], None)
    update_metric(db, metric, instruction="Другая инструкция")
    db.commit()
    llm = FakeLLM()

    assert metric_runs_step(db, 10, llm=llm) == 0

    assert llm.calls == [] and db.get(MetricRun, run.id).status == "stopped"
    assert _values(db, metric) == []


def test_rerun_is_idempotent(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    _posts(db, ch, 4)
    first = create_run(db, metric, [ch.id], None)
    db.commit()
    metric_runs_step(db, 10, llm=FakeLLM())
    assert db.get(MetricRun, first.id).status == "done"

    second = create_run(db, metric, [ch.id], None)
    assert second.total == 0
    metric_runs_step(db, 10, llm=FakeLLM())
    assert len(_values(db, metric)) == 4


# --- where to count (applies_to) and the cursor across restarts ------------------------------


def _channel_with_role(db, tg_id, role, status="active"):
    channel = _channel(db, tg_id, status=status)
    channel.role_main = role
    db.flush()
    return channel


def test_applicable_channel_ids(db):
    metric = _metric(db)
    news = _channel_with_role(db, 1, "news")
    other = _channel_with_role(db, 2, "analytics")
    rejected = _channel_with_role(db, 3, "news", status="rejected")
    extra = _channel(db, 4)
    extra.role_extra = "news"
    paused = _channel_with_role(db, 5, "news", status="paused")
    archived = _channel_with_role(db, 6, "news", status="archived")
    db.flush()
    idle = [rejected.id, paused.id, archived.id]

    assert applicable_channel_ids(db, metric, []) == [news.id, other.id, extra.id]  # all live
    assert applicable_channel_ids(db, metric, [other.id, *idle]) == [other.id]  # idle: never

    update_metric(db, metric, applies_to={"roles": ["news"]})
    assert applicable_channel_ids(db, metric, []) == [news.id, extra.id]  # role_main or extra
    assert applicable_channel_ids(db, metric, [news.id, other.id]) == [news.id]

    update_metric(db, metric, applies_to={"channel_ids": [other.id]})
    assert applicable_channel_ids(db, metric, []) == [other.id]
    assert applicable_channel_ids(db, metric, [news.id]) == []


def test_channel_outside_applies_to_is_not_counted_nor_sent(db):
    metric = create_metric(
        db,
        code="tone_news",
        name="Тон",
        instruction="Оцени тон",
        type="scale",
        params={"min": 1, "max": 5},
        status="active",
        applies_to={"roles": ["news"]},
    )
    news = _channel_with_role(db, 1, "news")
    other = _channel_with_role(db, 2, "analytics")
    news_posts = _posts(db, news, 3)
    other_posts = _posts(db, other, 4, start=100)

    assert count_pending(db, metric, [], None) == 3
    assert count_pending(db, metric, [other.id], None) == 0
    run = create_run(db, metric, [], None)
    assert run.total == 3
    db.commit()
    llm = FakeLLM()

    assert metric_runs_step(db, 10, llm=llm) == 3

    seen = {i for call in llm.calls for i in call["ids"]}
    assert seen == {p.id for p in news_posts}
    assert not seen & {p.id for p in other_posts}
    db.refresh(run)
    assert (run.status, run.done, run.values_saved) == ("done", 3, 3)


def test_role_change_acts_from_the_next_batch(db):
    metric = create_metric(
        db,
        code="tone_news",
        name="Тон",
        instruction="Оцени тон",
        type="scale",
        params={"min": 1, "max": 5},
        status="active",
        applies_to={"roles": ["news"]},
    )
    ch = _channel_with_role(db, 1, "news")
    _posts(db, ch, 45)
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    llm = FakeLLM()
    metric_runs_step(db, 1, llm=llm)
    assert len(llm.calls) == 1

    ch.role_main = "analytics"  # the metric no longer applies to the channel
    db.commit()
    metric_runs_step(db, 10, llm=llm)

    assert len(llm.calls) == 1
    db.refresh(run)
    assert (run.status, run.done) == ("done", 20)


def test_new_session_continues_from_cursor_not_from_values(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    posts = _posts(db, ch, 45)
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    first = FakeLLM(skip_ids={p.id for p in posts})  # no values at all: only the cursor remembers
    metric_runs_step(db, 1, llm=first)
    run_id = run.id

    second = FakeLLM(skip_ids={p.id for p in posts})
    with Session(db.get_bind(), join_transaction_mode="create_savepoint") as fresh:
        assert metric_runs_step(fresh, 10, llm=second) == 0

    db.refresh(run)
    assert (run.status, run.done, run.values_saved) == ("done", 45, 0)
    seen = [i for call in (first.calls + second.calls) for i in call["ids"]]
    assert len(seen) == len(set(seen)) == 45
    assert [len(c["ids"]) for c in second.calls] == [20, 5]
    assert db.get(MetricRun, run_id).cursor_post_id == posts[0].id


def test_stop_between_ticks_sends_no_more_batches(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    _posts(db, ch, 45)
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    llm = FakeLLM()
    metric_runs_step(db, 1, llm=llm)

    run.status = "stopped"  # the admin presses "stop" between ticks
    db.commit()
    assert metric_runs_step(db, 10, llm=llm) == 0

    assert len(llm.calls) == 1
    db.refresh(run)
    assert (run.status, run.done) == ("stopped", 20)


# --- worker ----------------------------------------------------------------------------------


def test_worker_has_metric_runs_step_after_forecast_link():
    names = [name for name, _ in worker_main.LLM_STEPS]
    assert names.index("metric_runs") == names.index("forecast_link") + 1
    assert worker_main.METRIC_RUN_BATCHES_PER_TICK == 10


def test_worker_metric_runs_wrapper_uses_batch_limit(db, monkeypatch):
    calls = []
    monkeypatch.setattr(worker_main, "metric_runs_step", lambda s, n: calls.append((s, n)) or 7)

    assert dict(worker_main.LLM_STEPS)["metric_runs"](db) == 7
    assert calls == [(db, 10)]


# --- rejected requests ------------------------------------------------------------------------


class RejectingLLM(FakeLLM):
    """Raises LLMRejected for every call whose batch contains a post of `bad_ids`."""

    def __init__(self, bad_ids, **kwargs):
        super().__init__(**kwargs)
        self.bad_ids = set(bad_ids)

    def __call__(self, session, **kwargs):
        ids = [int(i) for i in _POST_RE.findall(kwargs["user"])]
        if self.bad_ids & set(ids):
            self.calls.append({"ids": ids, **kwargs})
            raise LLMRejected("Запрос отклонён DeepSeek (HTTP 400): content risk")
        return super().__call__(session, **kwargs)


def test_rejected_post_is_skipped_and_other_values_are_saved(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    posts = _posts(db, ch, METRIC_ONLY_BATCH)
    bad = posts[7]
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    llm = RejectingLLM({bad.id})

    assert metric_runs_step(db, 10, llm=llm) == METRIC_ONLY_BATCH - 1

    db.refresh(run)
    assert run.status == "done" and run.done == METRIC_ONLY_BATCH  # the rejected post was sent
    assert run.values_saved == METRIC_ONLY_BATCH - 1
    saved = {v.post_id for v in _values(db, metric)}
    assert saved == {p.id for p in posts} - {bad.id}
    assert run.cost_usd > 0
    # The first call had all 20 posts; the rejected post was sent alone at the end of the split.
    assert len(llm.calls[0]["ids"]) == METRIC_ONLY_BATCH
    assert [bad.id] in [c["ids"] for c in llm.calls]


def test_all_posts_rejected_finishes_run_without_values(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    posts = _posts(db, ch, 3)
    run = create_run(db, metric, [ch.id], None)
    db.commit()

    assert metric_runs_step(db, 10, llm=RejectingLLM({p.id for p in posts})) == 0

    db.refresh(run)
    assert run.status == "done" and run.done == 3 and run.values_saved == 0
    assert _values(db, metric) == []


def test_rejected_posts_are_not_resent_by_a_later_step(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    posts = _posts(db, ch, 3)
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    metric_runs_step(db, 1, llm=RejectingLLM({posts[1].id}))
    llm = FakeLLM()

    metric_runs_step(db, 10, llm=llm)

    assert llm.calls == []  # the run is over; the rejected post is not sent again
    assert db.get(MetricRun, run.id).status == "done"
    assert db.get(Post, posts[1].id).status == "done"  # the post status is untouched


def test_auth_error_in_the_middle_of_split_keeps_saved_parts(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    posts = _posts(db, ch, 4)
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    # Call 1 (all four posts) is rejected, call 2 (first half) succeeds, call 3 hits a bad key.
    llm = FakeLLM(LLMRejected("400"), None, LLMAuthError("Ключ DeepSeek не принят (HTTP 401)"))

    with pytest.raises(LLMAuthError):
        metric_runs_step(db, 10, llm=llm)

    db.refresh(run)
    assert run.status == "running" and run.done == 2
    assert len(_values(db, metric)) == 2
    assert {v.post_id for v in _values(db, metric)} <= {p.id for p in posts}
