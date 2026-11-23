"""Worker pulse (heartbeat file) and the external monitor ping (`HEALTHCHECK_URL`)."""

import logging
import os
import threading
from contextlib import nullcontext

import httpx
import pytest
from pydantic import SecretStr

from core.collector.worker_tasks import TickResult
from core.config import Settings
from core.worker_status import redact
from worker import main as worker_main

URL = "https://hc.example.test/ping/secret-token-0042"


def _settings(url: str | None = URL) -> Settings:
    return Settings(
        database_url=SecretStr("postgresql+psycopg://u:fake-db-pw@h/d"),
        healthcheck_url=SecretStr(url) if url is not None else None,
    )


def _client(requests: list[httpx.Request], fail: bool = False) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if fail:
            raise httpx.ConnectError("no route")
        return httpx.Response(200, text="OK")

    return httpx.Client(transport=httpx.MockTransport(handler))


# --- touch_heartbeat ---------------------------------------------------------------------------


def test_touch_heartbeat_creates_and_updates_mtime(tmp_path):
    path = tmp_path / "heartbeat"

    worker_main.touch_heartbeat(str(path))
    assert path.exists()

    os.utime(path, (1_000_000, 1_000_000))
    worker_main.touch_heartbeat(str(path))
    assert path.stat().st_mtime > 1_000_000


def test_touch_heartbeat_swallows_errors(tmp_path):
    worker_main.touch_heartbeat(str(tmp_path / "no-such-dir" / "heartbeat"))  # must not raise


# --- run_llm_steps -----------------------------------------------------------------------------


def test_run_llm_steps_beats_after_every_step_including_failed(db):
    events: list[str] = []

    def ok(session):
        events.append("ok")
        return 1

    def broken(session):
        events.append("broken")
        raise RuntimeError("boom")

    steps = [("a", ok), ("b", broken), ("c", ok)]
    settings = Settings(
        database_url=SecretStr("postgresql+psycopg://u:fake-db-pw@h/d"),
        deepseek_api_key=SecretStr("key"),
    )

    worker_main.run_llm_steps(
        settings, lambda: nullcontext(db), steps, heartbeat=lambda: events.append("beat")
    )

    assert events == ["ok", "beat", "broken", "beat", "ok", "beat"]


def test_run_llm_steps_starts_no_step_after_stop(db):
    events: list[str] = []
    stop = threading.Event()

    def first(session):
        events.append("first")
        stop.set()  # SIGTERM while the step runs: it finishes, the next one does not start
        return 1

    steps = [("a", first), ("b", lambda s: events.append("second") or 1)]
    settings = Settings(
        database_url=SecretStr("postgresql+psycopg://u:fake-db-pw@h/d"),
        deepseek_api_key=SecretStr("key"),
    )

    result = worker_main.run_llm_steps(
        settings, lambda: nullcontext(db), steps, heartbeat=lambda: None, should_stop=stop.is_set
    )

    assert events == ["first"]
    assert result.results == {"a": 1}


# --- two loops: collection thread, LLM main thread ---------------------------------------------


class FakeStop:
    """`threading.Event` stand-in: set by the test; `wait` only records the seconds."""

    def __init__(self) -> None:
        self.flag = False
        self.waits: list[float] = []

    def is_set(self) -> bool:
        return self.flag

    def set(self) -> None:
        self.flag = True

    def wait(self, seconds: float) -> bool:
        self.waits.append(seconds)
        return self.flag


def _tick_result(telegram: str = "ok", polled: int = 0) -> TickResult:
    return TickResult(resolved=0, backfilled=0, polled=polled, errors=0, telegram=telegram)


def _fake_run_tick(*outcomes):
    """`run_tick` stand-in returning (or raising) the given outcomes in turn; records kwargs."""
    queue = list(outcomes)
    calls: list[dict] = []

    async def fake(session_factory, collector_factory, **kw):
        calls.append(kw)
        outcome = queue.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return fake, calls


def _capture_status(monkeypatch) -> list[dict]:
    """Stub the LLM tick's side effects; returns the kwargs of every `record_status` call."""
    recorded: list[dict] = []

    def fake_record(settings, session_factory, **kw):
        recorded.append(kw)
        return None

    monkeypatch.setattr(worker_main, "run_llm_steps", lambda *a, **kw: None)
    monkeypatch.setattr(worker_main, "record_status", fake_record)
    monkeypatch.setattr(worker_main, "ping_healthcheck", lambda *a, **kw: None)
    return recorded


def test_collect_loop_repeats_at_once_after_work_and_waits_when_idle(monkeypatch, caplog):
    stop = FakeStop()
    outcomes = [True, True, False, True, False]

    def fake_pass(state, session_factory, collector_factory, **kw):
        did_work = outcomes.pop(0)
        if not outcomes:
            stop.set()
        return did_work

    monkeypatch.setattr(worker_main, "collect_pass", fake_pass)
    with caplog.at_level(logging.INFO, logger="worker"):
        worker_main.collect_loop(stop, False, worker_main.CollectState(), lambda: nullcontext(None))

    # a waiting pass sleeps 15 s; a pass with work starts the next one at once
    assert stop.waits == [15, 15]
    assert "collector loop started" in caplog.text
    assert "collector loop stopped" in caplog.text


def test_collect_pass_passes_stop_and_heartbeat_to_run_tick(monkeypatch):
    fake, calls = _fake_run_tick(_tick_result(polled=2))
    monkeypatch.setattr(worker_main, "run_tick", fake)
    stop = threading.Event()
    beats: list[str] = []

    def beat():
        beats.append("beat")

    did_work = worker_main.collect_pass(
        worker_main.CollectState(),
        lambda: nullcontext(None),
        force_poll=True,
        should_stop=stop.is_set,
        heartbeat=beat,
    )

    assert did_work is True
    assert calls == [{"force_poll": True, "should_stop": stop.is_set, "heartbeat": beat}]
    assert beats == ["beat"]  # after the pass


def test_each_loop_beats_its_own_file(monkeypatch, tmp_path):
    llm_file, collect_file = tmp_path / "heartbeat", tmp_path / "heartbeat-collect"
    monkeypatch.setattr(worker_main, "HEARTBEAT_PATH", str(llm_file))
    monkeypatch.setattr(worker_main, "COLLECT_HEARTBEAT_PATH", str(collect_file))
    fake, _ = _fake_run_tick(_tick_result())
    monkeypatch.setattr(worker_main, "run_tick", fake)
    _capture_status(monkeypatch)
    state = worker_main.CollectState()

    worker_main.collect_pass(state, lambda: nullcontext(None))
    assert collect_file.exists() and not llm_file.exists()

    worker_main.llm_tick(state, lambda: nullcontext(None))
    assert llm_file.exists()


def test_pass_exception_keeps_the_loop_and_reaches_the_status_once(monkeypatch, caplog):
    stop = FakeStop()
    calls: list[int] = []

    async def fake(session_factory, collector_factory, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        stop.set()
        return _tick_result(polled=1)

    monkeypatch.setattr(worker_main, "run_tick", fake)
    recorded = _capture_status(monkeypatch)
    state = worker_main.CollectState()

    with caplog.at_level(logging.ERROR, logger="worker"):
        worker_main.collect_loop(
            stop, False, state, lambda: nullcontext(None), heartbeat=lambda: None
        )
    for _ in range(2):
        worker_main.llm_tick(state, lambda: nullcontext(None), heartbeat=lambda: None)

    assert len(calls) == 2  # the failed pass did not end the loop: it waited, then went on
    assert stop.waits == [15]
    assert "collect pass failed" in caplog.text
    assert [r["collector_error"] for r in recorded] == ["boom", None]


def test_llm_tick_takes_telegram_code_from_collect_state(monkeypatch):
    fake, _ = _fake_run_tick(_tick_result(telegram="flood_wait"))
    monkeypatch.setattr(worker_main, "run_tick", fake)
    recorded = _capture_status(monkeypatch)
    state = worker_main.CollectState()

    worker_main.llm_tick(state, lambda: nullcontext(None), heartbeat=lambda: None)
    worker_main.collect_pass(state, lambda: nullcontext(None), heartbeat=lambda: None)
    worker_main.llm_tick(state, lambda: nullcontext(None), heartbeat=lambda: None)

    assert [r["telegram"] for r in recorded] == ["ok", "flood_wait"]


def test_stop_ends_both_loops_and_joins_the_collector_thread(monkeypatch, caplog):
    stop = threading.Event()
    passes: list[str] = []
    ticks: list[bool] = []

    def fake_pass(state, session_factory, collector_factory, **kw):
        passes.append(threading.current_thread().name)
        return False

    def fake_tick(state, session_factory, *, should_stop):
        ticks.append(should_stop())
        stop.set()  # SIGTERM during the first LLM tick

    monkeypatch.setattr(worker_main, "collect_pass", fake_pass)
    monkeypatch.setattr(worker_main, "llm_tick", fake_tick)

    with caplog.at_level(logging.INFO, logger="worker"):
        worker_main.run_loops(stop, lambda: nullcontext(None))

    assert ticks == [False]
    assert set(passes) <= {"collector"}
    assert not any(t.name == "collector" for t in threading.enumerate())
    assert "collector loop stopped" in caplog.text


def test_once_runs_one_pass_then_one_llm_tick(monkeypatch):
    events: list[tuple] = []
    for name in ("configure_logging", "warn_if_fallback_key", "sync_prompts_at_startup"):
        monkeypatch.setattr(worker_main, name, lambda *a, **kw: None)
    monkeypatch.setattr(worker_main, "import_at_startup", lambda *a, **kw: None)
    monkeypatch.setattr(
        worker_main,
        "collect_pass",
        lambda state, sf, **kw: events.append(("pass", kw["force_poll"])) or True,
    )
    monkeypatch.setattr(worker_main, "llm_tick", lambda state, sf: events.append(("tick",)))
    monkeypatch.setattr(worker_main, "run_loops", lambda *a, **kw: events.append(("loops",)))

    worker_main.main(["--once", "--force-poll"])

    assert events == [("pass", True), ("tick",)]


# --- ping_healthcheck --------------------------------------------------------------------------


def test_ping_ok_requests_plain_url():
    requests: list[httpx.Request] = []

    worker_main.ping_healthcheck(
        _settings(), {"telegram": "ok", "deepseek": "ok"}, client=_client(requests)
    )

    assert [str(r.url) for r in requests] == [URL]
    assert requests[0].method == "GET"


@pytest.mark.parametrize(
    "status",
    [
        None,
        {"telegram": "no_account", "deepseek": "ok"},
        {"telegram": "ok", "deepseek": "no_key"},
        {"telegram": "flood_wait", "deepseek": "ok"},
        {"telegram": "ok", "deepseek": "rejected"},
    ],
)
def test_ping_problem_requests_fail_path(status):
    requests: list[httpx.Request] = []

    worker_main.ping_healthcheck(_settings(URL + "/"), status, client=_client(requests))

    assert [str(r.url) for r in requests] == [URL + "/fail"]


def test_ping_transport_error_is_swallowed_and_url_not_logged(caplog):
    requests: list[httpx.Request] = []

    with caplog.at_level(logging.DEBUG):
        worker_main.ping_healthcheck(
            _settings(),
            {"telegram": "ok", "deepseek": "ok"},
            client=_client(requests, fail=True),
        )

    assert len(requests) == 1
    assert "ConnectError" in caplog.text
    assert "secret-token-0042" not in caplog.text
    assert "hc.example.test" not in caplog.text


def test_ping_without_url_makes_no_requests(monkeypatch):
    requests: list[httpx.Request] = []
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: requests.append(a))

    for settings in (_settings(None), _settings("  ")):
        worker_main.ping_healthcheck(
            settings, {"telegram": "ok", "deepseek": "ok"}, client=_client(requests)
        )
        worker_main.ping_healthcheck(settings, None)

    assert requests == []


def test_ping_without_client_uses_httpx_get_with_timeout(monkeypatch):
    calls = []
    monkeypatch.setattr(httpx, "get", lambda url, **kw: calls.append((url, kw)))

    worker_main.ping_healthcheck(_settings(), {"telegram": "ok", "deepseek": "ok"})

    assert calls == [(URL, {"timeout": 5})]


def test_redact_hides_healthcheck_url():
    text = redact(f"GET {URL} failed", _settings())

    assert URL not in text
    assert "secret-token-0042" not in text
    assert "***" in text
