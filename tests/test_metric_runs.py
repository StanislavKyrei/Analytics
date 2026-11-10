import re
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import Channel, Extraction, MetricRun, MetricValue, Post, Prompt
from core.llm_gateway import BudgetExceeded, LLMBadResponse, LLMResult, PeakHoursDeferred
from core.metrics.only import METRIC_ONLY_BATCH
from core.metrics.runs import create_run, metric_runs_step
from core.metrics.store import create_metric, set_status, update_metric
from core.prompts import save_snapshot
from worker import main as worker_main

BASE = datetime(2026, 11, 1, tzinfo=UTC)
_POST_RE = re.compile(r"=== Пост (\d+) \|")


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


def test_llm_error_stops_step_but_run_stays_running(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    _posts(db, ch, 5)
    run = create_run(db, metric, [ch.id], None)
    db.commit()

    assert metric_runs_step(db, 10, llm=FakeLLM(LLMBadResponse("bad"))) == 0

    db.refresh(run)
    assert run.status == "running" and run.cost_usd == 0


def test_batch_without_new_values_finishes_run(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    posts = _posts(db, ch, 3)
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    llm = FakeLLM(skip_ids={p.id for p in posts})

    assert metric_runs_step(db, 10, llm=llm) == 0

    db.refresh(run)
    assert (run.status, run.done, run.total) == ("done", 0, 3)
    assert len(llm.calls) == 1  # no endless loop


def test_posts_skipped_by_model_are_not_resent_within_step(db):
    metric = _metric(db)
    ch = _channel(db, 1)
    posts = _posts(db, ch, 30)
    top = {p.id for p in posts[-5:]}  # the newest five get no value
    run = create_run(db, metric, [ch.id], None)
    db.commit()
    llm = FakeLLM(skip_ids=top)

    assert metric_runs_step(db, 10, llm=llm) == 25

    db.refresh(run)
    assert run.status == "done" and run.done == 25
    seen = [i for call in llm.calls for i in call["ids"]]
    assert len(seen) == len(set(seen)) == 30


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


# --- worker ----------------------------------------------------------------------------------


def test_worker_has_metric_runs_step_after_extraction():
    names = [name for name, _ in worker_main.LLM_STEPS]
    assert names.index("metric_runs") == names.index("extraction") + 1
    assert worker_main.METRIC_RUN_BATCHES_PER_TICK == 10


def test_worker_metric_runs_wrapper_uses_batch_limit(db, monkeypatch):
    calls = []
    monkeypatch.setattr(worker_main, "metric_runs_step", lambda s, n: calls.append((s, n)) or 7)

    assert dict(worker_main.LLM_STEPS)["metric_runs"](db) == 7
    assert calls == [(db, 10)]
