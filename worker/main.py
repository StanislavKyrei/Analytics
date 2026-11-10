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

from sqlalchemy.orm import Session

from core.collector.telegram import TelegramCollector, make_client
from core.collector.worker_tasks import run_tick
from core.config import Settings, get_settings
from core.digest.schedule import digest_step
from core.extraction.step import extraction_step
from core.llm_gateway import BudgetExceeded, PeakHoursDeferred
from core.metrics.runs import metric_runs_step
from core.profile.profile import profile_step
from core.profile.quick import quick_analysis_step
from core.prompts import sync_prompts_at_startup

TICK_SECONDS = 60
EXTRACTION_BATCHES_PER_TICK = 10
METRIC_RUN_BATCHES_PER_TICK = 10

log = logging.getLogger("worker")


def _collector(settings: Settings, pause) -> TelegramCollector:
    return TelegramCollector(make_client(settings), pause=pause)


def _channel_quick(session: Session) -> int:
    return quick_analysis_step(session)


def _extraction(session: Session) -> int:
    return extraction_step(session, EXTRACTION_BATCHES_PER_TICK)


def _metric_runs(session: Session) -> int:
    return metric_runs_step(session, METRIC_RUN_BATCHES_PER_TICK)


def _digest(session: Session) -> int:
    return digest_step(session)


def _profile(session: Session) -> int:
    return profile_step(session)


# LLM steps in the order of a tick: (name, function(session) -> number of processed items).
LLM_STEPS: list[tuple[str, Callable[[Session], int]]] = [
    ("channel_quick", _channel_quick),
    ("extraction", _extraction),
    ("metric_runs", _metric_runs),
    ("digest", _digest),
    ("profile", _profile),
]

_warned_no_key = False


def _has_llm_key(settings: Settings) -> bool:
    key = settings.deepseek_api_key
    return key is not None and bool(key.get_secret_value().strip())


def run_llm_steps(
    settings: Settings,
    session_factory: Callable[[], AbstractContextManager[Session]],
    steps: list[tuple[str, Callable[[Session], int]]] | None = None,
) -> dict[str, int]:
    """Run the LLM steps one by one, each in its own session and try/except.

    Without `DEEPSEEK_API_KEY` all steps are skipped (warning once per process). `BudgetExceeded`
    ends the step until the next tick; a failed step does not stop the following ones.
    Returns {step name: processed count} for the steps that finished.
    """
    global _warned_no_key
    if not _has_llm_key(settings):
        if not _warned_no_key:
            log.warning("DEEPSEEK_API_KEY is not set: LLM steps are skipped")
            _warned_no_key = True
        return {}
    results: dict[str, int] = {}
    for name, step in LLM_STEPS if steps is None else steps:
        try:
            with session_factory() as session:
                results[name] = step(session)
        except BudgetExceeded as exc:
            log.warning("step %s stopped until the next tick: %s", name, exc)
        except PeakHoursDeferred as exc:
            log.info("step %s deferred (peak hours): %s", name, exc)
        except Exception:
            log.exception("step %s failed", name)
    if any(results.values()):
        log.info("llm steps: %s", results)
    return results


def tick(force_poll: bool = False) -> None:
    """One pass; never raises (an error is logged and the next tick starts as usual)."""
    from core.db.session import SessionLocal

    try:
        result = asyncio.run(
            run_tick(SessionLocal, _collector, get_settings(), force_poll=force_poll)
        )
        log.info(
            "tick: resolved=%s backfill=%s polled=%s errors=%s",
            result.resolved,
            result.backfilled,
            result.polled,
            result.errors,
        )
    except Exception:
        log.exception("tick failed")

    try:
        run_llm_steps(get_settings(), SessionLocal)
    except Exception:
        log.exception("llm steps failed")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m worker.main")
    parser.add_argument("--once", action="store_true", help="выполнить один тик и выйти")
    parser.add_argument(
        "--force-poll", action="store_true", help="опросить активные каналы, не дожидаясь интервала"
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    from core.db.session import SessionLocal

    sync_prompts_at_startup(SessionLocal)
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
