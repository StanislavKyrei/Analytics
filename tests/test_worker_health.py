"""Worker pulse (heartbeat file) and the external monitor ping (`HEALTHCHECK_URL`)."""

import logging
import os
from contextlib import nullcontext

import httpx
import pytest
from pydantic import SecretStr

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
