"""The single Jinja2 environment of the admin: filters, globals, the budget banner."""

import logging
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.templating import Jinja2Templates

from core import worker_status
from core.config import get_settings
from core.db.session import SessionLocal
from core.db.settings import get_setting
from core.llm_gateway.stats import month_spent

log = logging.getLogger(__name__)

TEXT_LIMIT = 1500  # longer post texts are cut in the feed; the full text is in Telegram

# Menu sections.
MENU = [
    ("/", "Сводка"),
    ("/channels", "Каналы"),
    ("/metrics", "Метрики"),
    ("/prompts", "Промпты"),
    ("/forecasts", "Прогнозы"),
    ("/drafts", "Редакция"),
    ("/settings", "Расходы и настройки"),
    ("/dev", "Разработчик"),
]

STATUS_LABELS = {
    "new": "ожидает воркера",
    "review": "ждёт решения",
    "backfill": "загрузка истории",
    "active": "активен",
    "paused": "на паузе",
    "rejected": "отклонён",
}

# Factory of sessions for budget_banner(); tests replace it to use the test database.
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


def budget_banner() -> str | None:
    """Text of the 'limit reached' banner, or None. A database error never breaks a page."""
    try:
        with session_factory() as session:
            limit = float(get_setting(session, "monthly_limit_usd", 20))
            spent = month_spent(session, datetime.now(UTC))
    except Exception:
        log.exception("Cannot check the monthly LLM limit for the banner")
        return None
    if spent < limit:
        return None
    return (
        f"Лимит исчерпан: за месяц потрачено {usd(spent)} из {usd(limit)}. "
        "Вызовы DeepSeek остановлены до следующего месяца или до повышения лимита."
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
templates.env.globals["menu"] = MENU
templates.env.globals["status_label"] = status_label
templates.env.globals["budget_banner"] = budget_banner
templates.env.globals["worker_banner"] = worker_banner
