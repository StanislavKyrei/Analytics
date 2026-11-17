"""Worker loop: one tick per minute (collection of channels, then LLM steps).
`--once` runs a single tick; `--force-poll` also polls active channels regardless of
`poll_interval_hours`."""

import argparse
import asyncio
import logging
import signal
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx
from sqlalchemy.orm import Session

from core.alerts import check_and_send
from core.collector.telegram import TelegramCollector, make_client
from core.collector.worker_tasks import run_tick
from core.config import Settings, get_settings
from core.digest.schedule import digest_step
from core.digest.theses import theses_step
from core.env_import import import_at_startup
from core.extraction.step import extraction_step
from core.llm_gateway import BudgetExceeded, LLMAuthError, PeakHoursDeferred
from core.llm_gateway.registry import llm_routes, model_ready
from core.metrics.runs import metric_runs_step
from core.profile.profile import profile_step
from core.profile.quick import quick_analysis_step
from core.prompts import sync_prompts_at_startup
from core.questions.hints import outcome_hint_step
from core.questions.link import forecast_link_step
from core.secrets_box import fallback_key_in_use
from core.telegram_setup import ClientParams
from core.worker_status import build_status, write_status

TICK_SECONDS = 60
EXTRACTION_BATCHES_PER_TICK = 10
METRIC_RUN_BATCHES_PER_TICK = 10
# The container healthcheck looks at the mtime of this file (see docker-compose.yml).
HEARTBEAT_PATH = "/tmp/heartbeat"
HEALTHCHECK_TIMEOUT = 5

log = logging.getLogger("worker")


def touch_heartbeat(path: str = HEARTBEAT_PATH) -> None:
    """Update the mtime of the heartbeat file; any error is swallowed (it is only a signal)."""
    try:
        Path(path).touch()
    except Exception:
        pass


def ping_healthcheck(
    settings: Settings, status: dict | None, *, client: httpx.Client | None = None
) -> None:
    """GET `HEALTHCHECK_URL` (or `<url>/fail` if the tick was not healthy); never raises.

    Fail: no status, or `telegram` / `deepseek` is not "ok". Only the exception class name is
    logged: the URL contains a secret token. Without the URL nothing is requested.
    """
    secret = settings.healthcheck_url
    url = secret.get_secret_value().strip() if secret is not None else ""
    if not url:
        return
    healthy = (
        status is not None and status.get("telegram") == "ok" and status.get("deepseek") == "ok"
    )
    if not healthy:
        url = url.rstrip("/") + "/fail"
    try:
        if client is not None:
            client.get(url, timeout=HEALTHCHECK_TIMEOUT)
        else:
            httpx.get(url, timeout=HEALTHCHECK_TIMEOUT)
    except Exception as exc:
        log.warning("healthcheck ping failed: %s", type(exc).__name__)


def configure_logging() -> None:
    """Root logging at INFO; httpx/httpcore at WARNING (their INFO lines contain the Bot API
    URL with the bot token)."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def _collector(params: ClientParams, pause) -> TelegramCollector:
    return TelegramCollector(
        make_client(params.api_id, params.api_hash, params.session), pause=pause
    )


def _channel_quick(session: Session) -> int:
    return quick_analysis_step(session)


def _extraction(session: Session) -> int:
    return extraction_step(session, EXTRACTION_BATCHES_PER_TICK)


def _forecast_link(session: Session) -> int:
    return forecast_link_step(session)


def _metric_runs(session: Session) -> int:
    return metric_runs_step(session, METRIC_RUN_BATCHES_PER_TICK)


def _digest(session: Session) -> int:
    return digest_step(session)


def _theses(session: Session) -> int:
    return theses_step(session)


def _outcome_hint(session: Session) -> int:
    return outcome_hint_step(session)


def _profile(session: Session) -> int:
    return profile_step(session)


# LLM steps in the order of a tick: (name, function(session) -> number of processed items).
LLM_STEPS: list[tuple[str, Callable[[Session], int]]] = [
    ("channel_quick", _channel_quick),
    ("extraction", _extraction),
    ("forecast_link", _forecast_link),
    ("metric_runs", _metric_runs),
    ("digest", _digest),
    ("theses", _theses),
    ("outcome_hint", _outcome_hint),
    ("profile", _profile),
]

# Route (`settings.llm_routes` key) of the model of each LLM step; a missing step uses `default`.
STEP_ROUTES = {
    "channel_quick": "channel_quick",
    "extraction": "extraction",
    "forecast_link": "forecast_link",
    "metric_runs": "metric_run",
    "digest": "digest",
    "theses": "theses",
    "outcome_hint": "outcome_hint",
    "profile": "profile",
}

_warned: set[tuple[str, str]] = set()  # (step, reason) pairs already logged in this process


def _skipped_steps(
    settings: Settings,
    session_factory: Callable[[], AbstractContextManager[Session]],
    names: list[str],
) -> dict[str, str]:
    """{step name: reason} for the steps whose model is not ready; warns once per (step, reason).

    A failure of the check itself (no database) is logged and skips all the steps.
    """
    try:
        with session_factory() as session:
            routes = llm_routes(session)
            skipped: dict[str, str] = {}
            for name in names:
                model_id = routes[STEP_ROUTES.get(name, "default")] or routes["default"]
                if model_id is None:
                    reason = "не назначена модель LLM по умолчанию"
                else:
                    reason = model_ready(session, model_id, settings)
                if reason is not None:
                    skipped[name] = reason
    except Exception:
        log.exception("checking LLM models failed: LLM steps are skipped")
        return dict.fromkeys(names, "проверка моделей не удалась")
    for name, reason in skipped.items():
        if (name, reason) not in _warned:
            _warned.add((name, reason))
            log.warning("step %s skipped: %s", name, reason)
    return skipped


@dataclass
class LLMStepsResult:
    """Outcome of one pass over the LLM steps.

    `results` — {step name: processed count} for the steps that finished; `auth_failed` — the
    LLM key was not accepted (the remaining steps were skipped); `last_error` — (step name,
    text) of the last step that failed with an exception other than budget/peak deferral.
    """

    results: dict[str, int] = field(default_factory=dict)
    auth_failed: bool = False
    last_error: tuple[str, str] | None = None


def run_llm_steps(
    settings: Settings,
    session_factory: Callable[[], AbstractContextManager[Session]],
    steps: list[tuple[str, Callable[[Session], int]]] | None = None,
    heartbeat: Callable[[], None] = touch_heartbeat,
) -> LLMStepsResult:
    """Run the LLM steps one by one, each in its own session and try/except.

    Before the steps the model of every step is checked (`model_ready`): a step whose model is not
    ready (no key, disabled) is skipped, with one warning per process for each (step, reason).
    `BudgetExceeded` ends the step until the next tick; a failed step does not stop the following
    ones. `LLMAuthError` (key not accepted) logs one warning and skips the remaining steps of the
    tick; the next tick tries again. `heartbeat` is called after every step, also a failed one.
    """
    outcome = LLMStepsResult()
    todo = LLM_STEPS if steps is None else steps
    skipped = _skipped_steps(settings, session_factory, [name for name, _ in todo])
    for name, step in todo:
        if name in skipped:
            continue
        try:
            with session_factory() as session:
                outcome.results[name] = step(session)
        except LLMAuthError as exc:
            log.warning("step %s: %s; the remaining LLM steps of this tick are skipped", name, exc)
            outcome.auth_failed = True
            outcome.last_error = (name, str(exc))
            break
        except BudgetExceeded as exc:
            log.warning("step %s stopped until the next tick: %s", name, exc)
        except PeakHoursDeferred as exc:
            log.info("step %s deferred (peak hours): %s", name, exc)
        except Exception as exc:
            log.exception("step %s failed", name)
            outcome.last_error = (name, str(exc))
        finally:
            heartbeat()
    if any(outcome.results.values()):
        log.info("llm steps: %s", outcome.results)
    return outcome


def record_status(
    settings: Settings,
    session_factory: Callable[[], AbstractContextManager[Session]],
    *,
    telegram: str,
    llm: LLMStepsResult | None,
    collector_error: str | None,
    now: datetime | None = None,
) -> dict | None:
    """Write `worker_status` at the end of a tick; a failure is logged and never raised.

    Returns the written status, or `None` if writing failed.

    A step error of the LLM steps wins over the collector error (it happened later in the tick).
    """
    try:
        last_error = llm.last_error if llm is not None else None
        if last_error is None and collector_error is not None:
            last_error = ("collector", collector_error)
        with session_factory() as session:
            status = build_status(
                settings,
                session,
                telegram=telegram,
                auth_failed=llm.auth_failed if llm is not None else False,
                last_error=last_error,
                now=now or datetime.now(UTC),
            )
            write_status(session, status)
            session.commit()
            return status
    except Exception:
        log.exception("writing worker status failed")
        return None


def _send_alerts(
    session_factory: Callable[[], AbstractContextManager[Session]],
    status: dict | None,
    now: datetime | None = None,
) -> list[str]:
    """Send urgent notifications for the status just written; never raises.

    Own session, committed here. Without a status (writing failed) nothing is checked. Only the
    names of the sent events are logged, never the status contents.
    """
    if status is None:
        return []
    try:
        with session_factory() as session:
            sent = check_and_send(session, status, now=now or datetime.now(UTC))
            session.commit()
    except Exception:
        log.exception("sending urgent alerts failed")
        return []
    if sent:
        log.info("urgent alerts sent: %s", ", ".join(sent))
    return sent


def tick(force_poll: bool = False) -> None:
    """One pass; never raises (an error is logged and the next tick starts as usual)."""
    from core.db.session import SessionLocal

    settings = get_settings()
    telegram = "ok"
    collector_error: str | None = None
    llm: LLMStepsResult | None = None
    try:
        result = asyncio.run(run_tick(SessionLocal, _collector, force_poll=force_poll))
        telegram = result.telegram
        log.info(
            "tick: resolved=%s backfill=%s polled=%s rechecked=%s errors=%s",
            result.resolved,
            result.backfilled,
            result.polled,
            result.rechecked,
            result.errors,
        )
    except Exception as exc:
        log.exception("tick failed")
        collector_error = str(exc) or type(exc).__name__
    touch_heartbeat()

    try:
        llm = run_llm_steps(settings, SessionLocal)
    except Exception:
        log.exception("llm steps failed")

    status = record_status(
        settings, SessionLocal, telegram=telegram, llm=llm, collector_error=collector_error
    )
    touch_heartbeat()
    _send_alerts(SessionLocal, status)
    ping_healthcheck(settings, status)


def warn_if_fallback_key(settings: Settings) -> None:
    """Log once at startup if secrets are encrypted with the key derived from POSTGRES_PASSWORD."""
    if fallback_key_in_use(settings):
        log.warning(
            "SECRETS_KEY is not set: the encryption key is derived from POSTGRES_PASSWORD. "
            "Set SECRETS_KEY and re-encrypt the stored secrets."
        )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m worker.main")
    parser.add_argument("--once", action="store_true", help="выполнить один тик и выйти")
    parser.add_argument(
        "--force-poll", action="store_true", help="опросить активные каналы, не дожидаясь интервала"
    )
    args = parser.parse_args(argv)

    configure_logging()
    warn_if_fallback_key(get_settings())
    from core.db.session import SessionLocal

    sync_prompts_at_startup(SessionLocal)
    imported = import_at_startup(get_settings(), SessionLocal)
    if imported is not None:
        log.info("env import: %s", ", ".join(imported) if imported else "nothing to import")
    if args.once:
        tick(force_poll=args.force_poll)
        return

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    while not stop.is_set():
        tick(force_poll=args.force_poll)
        stop.wait(TICK_SECONDS)


if __name__ == "__main__":
    main()
