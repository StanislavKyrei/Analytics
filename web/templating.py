"""The single Jinja2 environment of the admin: filters, globals, the budget banner."""

import logging
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select

from core import worker_status
from core.config import get_settings
from core.db.models import Channel, Draft
from core.db.session import SessionLocal
from core.db.settings import get_setting
from core.forecasts import count_forecasts
from core.llm_gateway.stats import month_spent
from core.metrics.store import METRIC_INSTRUCTION_MAX, METRIC_NAME_MAX
from core.prompts import PROMPT_TEXT_MAX

log = logging.getLogger(__name__)

TEXT_LIMIT = 1500  # longer post texts are cut in the feed; the full text is in Telegram

# Menu sections.
MENU = [
    ("/", "Сводка"),
    ("/stories", "Сюжеты"),
    ("/channels", "Каналы"),
    ("/questions", "Вопросы"),
    ("/metrics", "Метрики"),
    ("/prompts", "Промпты"),
    ("/gold", "Эталон"),
    ("/forecasts", "Прогнозы"),
    ("/drafts", "Редакция"),
    ("/settings", "Расходы и настройки"),
    ("/llm", "Модели LLM"),
    ("/dev", "Разработчик"),
]

STATUS_LABELS = {
    "new": "ожидает воркера",
    "review": "ждёт решения",
    "backfill": "загрузка истории",
    "active": "активен",
    "paused": "на паузе",
    "archived": "архив",
    "rejected": "отклонён",
}

# Sidebar groups: paths only, titles come from MENU.
MENU_GROUPS = [
    ("Анализ", ["/", "/stories", "/channels", "/questions", "/forecasts", "/metrics"]),
    ("Публикация", ["/drafts"]),
    ("Система", ["/prompts", "/gold", "/settings", "/llm", "/dev"]),
]

# Badge tone of every status; same name in different tables means the same tone.
STATUS_TONES = {
    # channels
    "new": "info",
    "review": "warn",
    "backfill": "info",
    "active": "ok",
    "paused": "muted",
    "archived": "muted",
    "rejected": "fail",
    # drafts
    "draft": "muted",
    "approved": "accent",
    "publishing": "warn",
    "published": "ok",
    # metrics
    "off": "muted",
    # metric runs
    "pending": "info",
    "running": "accent",
    "done": "ok",
    "stopped": "muted",
    # posts
    "skipped": "muted",
    "error": "fail",
    # forecasts
    "open": "info",
    "due": "warn",
    "resolved": "ok",
    "unverifiable": "muted",
    # question edges (`rejected` is above: same tone)
    "suggested": "warn",
    "confirmed": "ok",
    # telegram accounts
    "code_sent": "info",
    "password_needed": "warn",
    "authorized": "ok",
    "disabled": "muted",
}

# Collector account membership (`channels.subscription`): label and badge tone of each state.
# `error` is shown as `ошибка: <subscription_error>` (a fixed `SUB_ERR_*` text).
SUBSCRIPTION_LABELS = {
    "none": "нет",
    "want_join": "подписываюсь…",
    "joined": "подписан",
    "pending": "заявка отправлена",
    "want_leave": "отписываюсь…",
    "error": "ошибка",
}
SUBSCRIPTION_TONES = {
    "none": "muted",
    "want_join": "info",
    "joined": "ok",
    "pending": "warn",
    "want_leave": "info",
    "error": "fail",
}

# Factory of sessions for the banners and sidebar counters; tests replace it with the test database.
session_factory = SessionLocal


def local_dt(value: datetime | None) -> str:
    """UTC datetime -> 'dd.mm.yyyy HH:MM' in the app time zone."""
    if value is None:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(ZoneInfo(get_settings().app_tz)).strftime("%d.%m.%Y %H:%M")


def clip(text: str, limit: int = TEXT_LIMIT) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def usd(value: float | None) -> str:
    """Money for the UI: 4 decimals below one dollar (prices per post are tiny), else 2."""
    if value is None:
        return "—"
    return f"${value:.4f}" if abs(value) < 1 else f"${value:.2f}"


def format_metric_value(value: object, type: str | None = None) -> str:  # noqa: A002
    """Metric value for the UI: да/нет, list through commas, empty -> 'нет значения'."""
    if value is None or value == "" or value == []:
        return "нет значения"
    if isinstance(value, bool):
        return "да" if value else "нет"
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    if type == "number" and isinstance(value, float):
        return f"{value:.2f}".rstrip("0").rstrip(".")
    return str(value)


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status)


def status_tone(status: str) -> str:
    """Badge tone for a status; unknown -> 'muted'."""
    return STATUS_TONES.get(status, "muted")


def subscription_label(state: str, error: str | None = None) -> str:
    """Label of a subscription state; `error` gets its fixed text: 'ошибка: <text>'."""
    label = SUBSCRIPTION_LABELS.get(state, state)
    return f"{label}: {error}" if state == "error" and error else label


def subscription_tone(state: str) -> str:
    """Badge tone of a subscription state; unknown -> 'muted'."""
    return SUBSCRIPTION_TONES.get(state, "muted")


def menu_groups() -> list[tuple[str, list[tuple[str, str]]]]:
    """Sidebar groups as (group, [(path, title), ...])."""
    titles = dict(MENU)
    return [(group, [(path, titles[path]) for path in paths]) for group, paths in MENU_GROUPS]


def _month_budget() -> tuple[float, float]:
    """(spent, limit) in USD for the current month: one trip to the database."""
    with session_factory() as session:
        limit = float(get_setting(session, "monthly_limit_usd", 20))
        spent = month_spent(session, datetime.now(UTC))
    return spent, limit


def budget_meter() -> dict:
    """{'spent', 'limit', 'share'} of the monthly budget (share = spent / limit, 1.0 if limit <= 0).

    Empty dict on a database error: a page never fails because of it.
    """
    try:
        spent, limit = _month_budget()
    except Exception:
        log.exception("Cannot read the monthly LLM budget for the sidebar")
        return {}
    share = spent / limit if limit > 0 else 1.0
    return {"spent": spent, "limit": limit, "share": share}


def nav_counts() -> dict[str, int]:
    """Counters for the sidebar: channels to review, forecasts due, drafts in work.

    Empty dict on a database error: a page never fails because of it.
    """
    try:
        with session_factory() as session:
            n_review = session.scalar(
                select(func.count()).select_from(Channel).where(Channel.status == "review")
            )
            n_drafts = session.scalar(
                select(func.count())
                .select_from(Draft)
                .where(Draft.status.in_(("draft", "approved", "publishing")))
            )
            n_due = count_forecasts(session, None, "due")
    except Exception:
        log.exception("Cannot count the items for the sidebar")
        return {}
    return {"/channels": n_review or 0, "/forecasts": n_due, "/drafts": n_drafts or 0}


def budget_banner(meter: dict | None = None) -> str | None:
    """Text of the 'limit reached' banner, or None. A database error never breaks a page.

    With `meter` (from budget_meter()) the text is built from it without the database.
    """
    if meter is None:
        try:
            spent, limit = _month_budget()
        except Exception:
            log.exception("Cannot check the monthly LLM limit for the banner")
            return None
    elif not meter:
        return None
    else:
        spent, limit = meter["spent"], meter["limit"]
    if spent < limit:
        return None
    return (
        f"Лимит исчерпан: за месяц потрачено {usd(spent)} из {usd(limit)}. "
        "Вызовы LLM остановлены до следующего месяца или до повышения лимита."
    )


def worker_banner() -> str | None:
    """Text of the 'worker is not running' banner, or None. A database error never breaks a page."""
    try:
        with session_factory() as session:
            status = get_setting(session, worker_status.SETTING_KEY)
    except Exception:
        log.exception("Cannot read the worker status for the banner")
        return None
    ts = worker_status.parse_ts(status)
    if ts is None:
        return (
            "Воркер не работает: он ещё не записал состояние. "
            "Проверьте контейнер worker (docker compose logs worker)."
        )
    if datetime.now(UTC) - ts > worker_status.WORKER_STALE:
        return (
            f"Воркер не работает: последний тик был {local_dt(ts)}. "
            "Проверьте контейнер worker (docker compose logs worker)."
        )
    return None


templates = Jinja2Templates(directory=Path(__file__).resolve().parent / "templates")
templates.env.filters["local_dt"] = local_dt
templates.env.filters["clip"] = clip
templates.env.filters["usd"] = usd
templates.env.filters["metric_value"] = format_metric_value
templates.env.globals["text_limits"] = {
    "prompt_text": PROMPT_TEXT_MAX,
    "metric_name": METRIC_NAME_MAX,
    "metric_instruction": METRIC_INSTRUCTION_MAX,
}
templates.env.globals["menu"] = MENU
templates.env.globals["menu_groups"] = menu_groups()
templates.env.globals["status_label"] = status_label
templates.env.globals["status_tone"] = status_tone
templates.env.globals["subscription_label"] = subscription_label
templates.env.globals["subscription_tone"] = subscription_tone
templates.env.globals["budget_banner"] = budget_banner
templates.env.globals["budget_meter"] = budget_meter
templates.env.globals["nav_counts"] = nav_counts
templates.env.globals["worker_banner"] = worker_banner
