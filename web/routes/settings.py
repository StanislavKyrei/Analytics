"""Costs and settings page: LLM spending, budget left, recent calls (view only)."""

import math
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core import worker_status
from core.alerts import DISK_FREE_MIN_PCT
from core.collector.channels import (
    MAX_COLLECT_CONCURRENCY,
    MIN_POLL_INTERVAL_MINUTES,
    collect_concurrency,
    poll_interval,
    request_pause,
)
from core.db.models import Channel, LlmUsage
from core.db.settings import get_setting, set_setting
from core.forecasts import recompute_probabilities
from core.llm_gateway.stats import (
    avg_cost_per_item,
    cache_share,
    month_spent,
    spent_by_day,
    spent_by_purpose,
)
from core.profile.view import VIEW_SCHEDULE_KEY, view_schedule
from core.topics import load_topics
from web.deps import SessionDep
from web.templating import templates

CALLS_LIMIT = 50
# Upper bound of the monthly LLM limit accepted by the form; raise it here, not in the form.
MAX_MONTHLY_LIMIT_USD = 100
# Form bounds of the "Сбор из Telegram" section (the readers in core accept wider values).
MAX_POLL_INTERVAL_MINUTES = 1440
MIN_REQUEST_PAUSE_SECONDS = 0.5
MAX_REQUEST_PAUSE_SECONDS = 30

PURPOSE_LABELS = {
    "ping": "проверка связи",
    "extraction": "извлечение",
    "extraction_trial": "пробный прогон извлечения",
    "metric_trial": "пробный прогон метрики",
    "metric_run": "пересчёт метрик",
    "digest": "сводка",
    "channel_quick": "быстрый анализ канала",
    "profile": "профиль канала",
    "draft": "черновик поста",
    "theses": "тезисы",
    "forecast_link": "привязка прогнозов",
    "outcome_hint": "подсказка исходов",
}

router = APIRouter()


def purpose_label(purpose: str) -> str:
    return PURPOSE_LABELS.get(purpose, purpose)


def budget_overview(session: Session, now: datetime | None = None) -> dict:
    """Month spend and what is left until the limit and until the backfill reserve."""
    now = now or datetime.now(UTC)
    limit = float(get_setting(session, "monthly_limit_usd", 20))
    reserve = float(get_setting(session, "reserve_usd", 8))
    spent = month_spent(session, now)
    return {
        "limit": limit,
        "reserve": reserve,
        "spent": spent,
        # Backfill stops at limit - reserve; daily work goes up to the limit.
        "left_limit": max(limit - spent, 0.0),
        "left_reserve": max(limit - reserve - spent, 0.0),
    }


def recent_calls(session: Session, n: int = CALLS_LIMIT) -> list[LlmUsage]:
    return list(
        session.scalars(select(LlmUsage).order_by(LlmUsage.ts.desc(), LlmUsage.id.desc()).limit(n))
    )


# Hints for what is not set / not working. LLM providers and models are set up in the "LLM models"
# section (/llm); Telegram, the bot and the chats live in the database and are set up in the
# developer section. Secret values are never shown.
DEV_SECTION = "в разделе «Разработчик» (/dev)"
TELEGRAM_HINTS = {
    "no_account": f"Добавьте аккаунт и сделайте его активным {DEV_SECTION}",
    "not_authorized": f"Аккаунт не авторизован: войдите заново {DEV_SECTION}",
    "secret_unreadable": f"Секрет не читается: введите данные заново {DEV_SECTION}",
}
LLM_HINT = "Проверьте ключ и включённость назначенных моделей в разделе «Модели LLM» (/llm)"
DEEPSEEK_HINTS = {"no_key": LLM_HINT, "rejected": LLM_HINT}
FLAG_ROWS = (
    ("bot", "Бот"),
    ("urgent_chat", "Срочные уведомления"),
    ("digest_chat", "Уведомление о сводке"),
    ("publish_chat", "Канал публикации"),
)
FLAG_HINT = f"Настройте {DEV_SECTION}"
CHANNELS_SECTION = "«Каналы» (/channels)"
KEY_FALLBACK_TEXT = (
    "запасной (из POSTGRES_PASSWORD) — задайте SECRETS_KEY и выполните перешифрование"
)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def format_size(size_bytes: float) -> str:
    """Database size: MB below one GB, GB above."""
    gb = size_bytes / worker_status.GB
    if gb >= 1:
        return f"{gb:.1f} ГБ"
    return f"{size_bytes / 1024**2:.0f} МБ"


def _disk_rows(status: dict) -> list[dict]:
    """Rows 'Диск' and 'Размер базы'; a missing or unmeasured field (old status) gives no row."""
    rows = []
    pct = _number(status.get("disk_free_pct"))
    if pct is not None:
        gb = _number(status.get("disk_free_gb"))
        low = pct < DISK_FREE_MIN_PCT
        rows.append(
            {
                "label": "Диск",
                "value": f"свободно {pct:.1f}%" + (f" ({gb:.1f} ГБ)" if gb is not None else ""),
                "ok": not low,
                "tone": "warn" if low else None,
                "hint": None,
            }
        )
    size = _number(status.get("db_size_bytes"))
    if size is not None:
        rows.append(
            {
                "label": "Размер базы",
                "value": format_size(size),
                "ok": True,
                "tone": "plain",
                "hint": None,
            }
        )
    return rows


def _subscription_row(session: Session) -> dict:
    """Row 'Ошибки подписки на каналы': a live count (not from the status), `warn` when > 0."""
    errors = session.scalar(select(func.count(Channel.id)).where(Channel.subscription == "error"))
    return {
        "label": "Ошибки подписки на каналы",
        "value": f"{errors} — см. {CHANNELS_SECTION}" if errors else "0",
        "ok": not errors,
        "tone": "warn" if errors else None,
        "hint": None,
    }


def system_state(session: Session) -> dict:
    """The 'system state' block: rows (label, value, ok, hint) from `settings.worker_status`."""
    status = get_setting(session, worker_status.SETTING_KEY)
    ts = worker_status.parse_ts(status)
    if ts is None:
        return {"ts": None, "rows": [], "last_error": None}
    telegram = str(status.get("telegram"))
    deepseek = str(status.get("deepseek"))
    rows = [
        {
            "label": "Telegram",
            "value": worker_status.TELEGRAM_LABELS.get(telegram, telegram),
            "ok": telegram == "ok",
            "hint": TELEGRAM_HINTS.get(telegram),
        },
        {
            "label": "LLM",
            "value": worker_status.DEEPSEEK_LABELS.get(deepseek, deepseek),
            "ok": deepseek == "ok",
            "hint": DEEPSEEK_HINTS.get(deepseek),
        },
    ]
    for key, label in FLAG_ROWS:
        is_set = status.get(key) is True
        rows.append(
            {
                "label": label,
                "value": "задан" if is_set else "не задан",
                "ok": is_set,
                "hint": None if is_set else FLAG_HINT,
            }
        )
    fallback = status.get("secrets_key_fallback")
    if isinstance(fallback, bool):  # old status without the field: no row
        rows.append(
            {
                "label": "Ключ шифрования секретов",
                "value": KEY_FALLBACK_TEXT if fallback else "задан",
                "ok": not fallback,
                "tone": "warn" if fallback else None,
                "hint": None,
            }
        )
    expired = status.get("digest_expired_7d")
    if isinstance(expired, int) and not isinstance(expired, bool):  # old status: no row
        rows.append(
            {
                "label": "Посты без сводки за 7 дней",
                "value": str(expired),
                "ok": expired == 0,
                "tone": "warn" if expired > 0 else None,
                "hint": None,
            }
        )
    rows.append(_subscription_row(session))
    rows.extend(_disk_rows(status))
    last_error = status.get("last_error")
    if isinstance(last_error, dict):
        last_error = {
            "step": str(last_error.get("step", "")),
            "text": str(last_error.get("text", "")),
            "at": worker_status.parse_ts({"ts": last_error.get("at")}),
        }
    else:
        last_error = None
    return {
        "ts": ts,
        "rows": rows,
        "posts_new": status.get("posts_new"),
        "posts_error": status.get("posts_error"),
        "last_error": last_error,
    }


def build_context(session: Session, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    by_day = spent_by_day(session, now)
    return {
        "system": system_state(session),
        "budget": budget_overview(session, now),
        "by_purpose": spent_by_purpose(session, now),
        "avg_post_cost": avg_cost_per_item(session, "extraction"),
        "cache_share": cache_share(session, "extraction"),
        "calls": recent_calls(session),
        "chart": {
            "days": [d.strftime("%d.%m") for d, _ in by_day],
            "costs": [round(cost, 6) for _, cost in by_day],
        },
        "sections": {name: section_state(session, name) for name in SECTIONS},
        "purpose_label": purpose_label,
    }


# --- Parsing and validation of the edit forms (pure functions, Russian messages) ---


def fmt_num(value: float) -> str:
    """Plain decimal text without exponent: 20 -> '20', 0.003 -> '0.003'."""
    return f"{value:.10f}".rstrip("0").rstrip(".") or "0"


def parse_number(raw: str, name: str) -> float:
    try:
        value = float((raw or "").strip().replace(",", "."))
    except ValueError:
        raise ValueError(f"«{name}»: ожидается число.") from None
    if not math.isfinite(value):
        raise ValueError(f"«{name}»: ожидается число.")
    return value


def parse_limits(limit_raw: str, reserve_raw: str) -> dict:
    limit = parse_number(limit_raw, "Лимит на месяц")
    reserve = parse_number(reserve_raw, "Резерв")
    if limit <= 0:
        raise ValueError("Лимит на месяц должен быть больше нуля.")
    if limit > MAX_MONTHLY_LIMIT_USD:
        raise ValueError(
            f"Лимит на месяц не больше ${MAX_MONTHLY_LIMIT_USD:g}: "
            "выше поднимайте константу в коде."
        )
    if reserve < 0:
        raise ValueError("Резерв не может быть отрицательным.")
    if reserve > limit:
        raise ValueError("Резерв не может быть больше лимита.")
    return {"monthly_limit_usd": limit, "reserve_usd": reserve}


def parse_int(raw: str, name: str) -> int:
    try:
        return int((raw or "").strip())
    except ValueError:
        raise ValueError(f"«{name}»: ожидается целое число.") from None


def parse_collection(poll_raw: str, concurrency_raw: str, pause_raw: str) -> dict:
    poll = parse_int(poll_raw, "Опрос каналов")
    concurrency = parse_int(concurrency_raw, "Каналов параллельно")
    pause = parse_number(pause_raw, "Пауза между запросами")
    if not MIN_POLL_INTERVAL_MINUTES <= poll <= MAX_POLL_INTERVAL_MINUTES:
        raise ValueError(
            f"Опрос каналов — от {MIN_POLL_INTERVAL_MINUTES} до {MAX_POLL_INTERVAL_MINUTES} мин."
        )
    if not 1 <= concurrency <= MAX_COLLECT_CONCURRENCY:
        raise ValueError(f"Каналов параллельно — от 1 до {MAX_COLLECT_CONCURRENCY}.")
    if not MIN_REQUEST_PAUSE_SECONDS <= pause <= MAX_REQUEST_PAUSE_SECONDS:
        raise ValueError(
            f"Пауза между запросами — от {fmt_num(MIN_REQUEST_PAUSE_SECONDS)} "
            f"до {fmt_num(MAX_REQUEST_PAUSE_SECONDS)} с."
        )
    return {
        "poll_interval_minutes": poll,
        "collect_concurrency": concurrency,
        "request_pause_seconds": pause,
    }


def parse_prices(raw: dict[str, str]) -> dict:
    prices = {key: parse_number(raw.get(key, ""), label) for key, label in PRICE_FIELDS}
    for key, label in PRICE_FIELDS:
        if key in ("input", "output") and prices[key] <= 0:
            # A zero price would make the budget meter and the limit blind to spending.
            raise ValueError(f"«{label}»: цена должна быть больше нуля.")
        if key == "input_cached" and prices[key] < 0:
            raise ValueError(f"«{label}»: цена не может быть отрицательной.")
    if prices["peak_multiplier"] < 1:
        raise ValueError("«Множитель в пик»: значение не может быть меньше 1.")
    return {"llm_prices": prices}


PEAK_RE = re.compile(r"^(\d{1,2})\s*[-–—]\s*(\d{1,2})$")


def parse_peak_hours(raw: str) -> dict:
    """'1-4, 6-10' -> [[1, 4], [6, 10]]: start hour included, end hour excluded (UTC)."""
    intervals = []
    for token in re.split(r"[,;]", raw or ""):
        token = token.strip()
        if not token:
            continue
        match = PEAK_RE.match(token)
        if not match:
            raise ValueError(f"«{token}»: ожидается интервал часов вида 1-4.")
        start, end = int(match[1]), int(match[2])
        if start > 24 or end > 24:
            raise ValueError(f"«{token}»: часы должны быть от 0 до 24.")
        if start >= end:
            raise ValueError(f"«{token}»: час начала должен быть меньше часа конца.")
        intervals.append([start, end])
    intervals.sort()
    for prev, cur in zip(intervals, intervals[1:], strict=False):
        if cur[0] < prev[1]:
            raise ValueError(f"Интервалы {prev[0]}-{prev[1]} и {cur[0]}-{cur[1]} пересекаются.")
    return {"peak_hours_utc": intervals}


TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def parse_digest_times(raw: str) -> dict:
    """'8:30, 19:00' -> ['08:30', '19:00'] (sorted, without duplicates)."""
    times = set()
    for token in re.split(r"[,;]", raw or ""):
        token = token.strip()
        if not token:
            continue
        match = TIME_RE.match(token)
        if not match:
            raise ValueError(f"«{token}»: время должно быть в формате ЧЧ:ММ (00:00–23:59).")
        times.add(f"{int(match[1]):02d}:{match[2]}")
    if not times:
        raise ValueError("Укажите хотя бы одно время сводки, например 08:30.")
    return {"digest_times": sorted(times)}


# Weekdays of the "Взгляд автора: расписание" select: ISO number (1 = Monday) -> label.
WEEKDAYS = (
    (1, "Пн"),
    (2, "Вт"),
    (3, "Ср"),
    (4, "Чт"),
    (5, "Пт"),
    (6, "Сб"),
    (7, "Вс"),
)


def parse_channel_view(weekday_raw: str, time_raw: str) -> dict:
    """('1', '6:00') -> {"channel_view_schedule": {"weekday": 1, "time": "06:00"}}."""
    weekday = (weekday_raw or "").strip()
    if weekday not in {str(n) for n, _ in WEEKDAYS}:
        raise ValueError("«День недели»: выберите день от понедельника до воскресенья.")
    token = (time_raw or "").strip()
    match = TIME_RE.match(token)
    if not match:
        raise ValueError(f"«{token}»: время должно быть в формате ЧЧ:ММ (00:00–23:59).")
    time_text = f"{int(match[1]):02d}:{match[2]}"
    return {VIEW_SCHEDULE_KEY: {"weekday": int(weekday), "time": time_text}}


def is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def valid_scale(scale: object) -> list[dict]:
    """Rows of a stored confidence scale that have an integer `level` and a numeric `probability`.

    The setting is JSON edited by hand or by other code: a broken row must not break the page.
    """
    if not isinstance(scale, list):
        return []
    return [
        row
        for row in scale
        if isinstance(row, dict)
        and isinstance(row.get("level"), int)
        and not isinstance(row["level"], bool)
        and is_number(row.get("probability"))
    ]


def parse_confidence(raw: dict[str, str], scale: object) -> dict:
    """Update `probability` of every level (field `p<level>`). Must not decrease with the level."""
    rows = valid_scale(scale)
    if not rows:
        raise ValueError(
            "Шкала уверенности в настройках повреждена или пуста: сохранить её из формы нельзя."
        )
    updated = []
    for row in rows:
        level = row["level"]
        probability = parse_number(raw.get(f"p{level}", ""), f"Уровень {level}")
        if not 0 <= probability <= 1:
            raise ValueError(f"«Уровень {level}»: вероятность должна быть от 0 до 1.")
        updated.append({**row, "probability": probability})
    ordered = sorted(updated, key=lambda r: r["level"])
    for lower, higher in zip(ordered, ordered[1:], strict=False):
        if higher["probability"] < lower["probability"]:
            raise ValueError(
                f"Вероятность уровня {higher['level']} не может быть меньше, "
                f"чем уровня {lower['level']}."
            )
    return {"confidence_scale": updated}


def parse_lines(raw: str, name: str) -> list[str]:
    """One item per line: trimmed, empty lines dropped, duplicates removed (order kept)."""
    items = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line or line in items:
            continue
        if len(line) > MAX_ITEM_LENGTH:
            raise ValueError(f"{name}: строка длиннее {MAX_ITEM_LENGTH} символов.")
        items.append(line)
    return items


TOPIC_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")


def _one_line(text: str) -> str:
    """Trim and collapse whitespace: topic titles and hints go into the prompt."""
    return " ".join((text or "").split())


def _topic_text(title: str, hint: str, label: str) -> tuple[str, str]:
    title, hint = _one_line(title), _one_line(hint)
    if not title:
        raise ValueError(f"{label}: название обязательно.")
    for field, value in (("название", title), ("подсказка", hint)):
        if len(value) > MAX_ITEM_LENGTH:
            raise ValueError(f"{label}: {field} длиннее {MAX_ITEM_LENGTH} символов.")
    return title, hint


def parse_topics(raw: dict, current: list[dict[str, str]]) -> dict:
    """Topics after the form: existing codes (title/hint edited, never removed) + a new one.

    `raw`: `rows` (list of `{code, title, hint}`; codes not in `current` are ignored, a missing
    existing code keeps its saved values) and `new_code`/`new_title`/`new_hint` (all empty = no
    new topic).
    """
    posted = {row.get("code"): row for row in raw.get("rows") or [] if isinstance(row, dict)}
    topics = []
    for topic in current:
        row = posted.get(topic["code"])
        title, hint = (row["title"], row["hint"]) if row else (topic["title"], topic["hint"])
        title, hint = _topic_text(title, hint, f"Тема «{topic['code']}»")
        topics.append({"code": topic["code"], "title": title, "hint": hint})
    new_code = (raw.get("new_code") or "").strip()
    new_title, new_hint = raw.get("new_title") or "", raw.get("new_hint") or ""
    if new_code or _one_line(new_title) or _one_line(new_hint):
        if not TOPIC_CODE_RE.match(new_code):
            raise ValueError(
                "Код новой темы: латиница в нижнем регистре, цифры и «_», "
                "начинается с буквы, от 2 до 40 символов."
            )
        if new_code in {t["code"] for t in current}:
            raise ValueError(f"Тема с кодом «{new_code}» уже есть.")
        title, hint = _topic_text(new_title, new_hint, "Новая тема")
        topics.append({"code": new_code, "title": title, "hint": hint})
    return {"topics": topics}


# --- Section state for the templates ---

SECTIONS = (
    "limits",
    "digest_times",
    "confidence",
    "roles",
    "schools",
    "sides",
    "topics",
    "steps",
    "collection",
    "channel_view",
)
# Paid worker steps the author switches on here: (settings key, label, purpose). The key is a
# bool, `False` by default in code; the step itself reads it first (`get_setting(..., False)`).
STEP_TOGGLES = [
    ("theses_enabled", "Тезисы", "theses"),
    ("forecast_link_enabled", "Привязка прогнозов", "forecast_link"),
    ("outcome_hint_enabled", "Подсказка исходов", "outcome_hint"),
    ("channel_view_enabled", "Взгляд автора", "channel_view"),
]
# Prices and peak hours are edited on the model card (/llm); parse_prices, parse_peak_hours and
# PRICE_FIELDS are shared with it.
PRICE_FIELDS = (
    ("input", "Вход"),
    ("input_cached", "Вход из кеша"),
    ("output", "Выход"),
    ("peak_multiplier", "Множитель в пик"),
)
MAX_ITEM_LENGTH = 100


def _step_enabled(session: Session, key: str) -> bool:
    return get_setting(session, key, False) is True


def step_rows(session: Session) -> list[dict]:
    """Rows of the "Платные шаги" section: label, flag, purpose and its spend this month."""
    spent = spent_by_purpose(session)
    return [
        {
            "key": key,
            "label": label,
            "purpose": purpose,
            "enabled": _step_enabled(session, key),
            "spent": spent.get(purpose, 0.0),
        }
        for key, label, purpose in STEP_TOGGLES
    ]


def section_form(session: Session, name: str) -> dict:
    """Current values of a section as the strings shown in its form."""
    if name == "limits":
        return {
            "limit": fmt_num(float(get_setting(session, "monthly_limit_usd", 20))),
            "reserve": fmt_num(float(get_setting(session, "reserve_usd", 8))),
        }
    if name == "digest_times":
        return {"times": ", ".join(get_setting(session, "digest_times", []) or [])}
    if name == "confidence":
        scale = valid_scale(get_setting(session, "confidence_scale", []))
        return {f"p{row['level']}": fmt_num(float(row["probability"])) for row in scale}
    if name == "topics":
        return {"rows": load_topics(session), "new_code": "", "new_title": "", "new_hint": ""}
    if name == "steps":
        return {"enabled": [key for key, _, _ in STEP_TOGGLES if _step_enabled(session, key)]}
    if name == "collection":
        return {
            "poll": fmt_num(poll_interval(session).total_seconds() / 60),
            "concurrency": str(collect_concurrency(session)),
            "pause": fmt_num(request_pause(session)),
        }
    if name == "channel_view":
        schedule = view_schedule(session)
        return {"weekday": str(schedule["weekday"]), "time": schedule["time"]}
    return {"text": "\n".join(get_setting(session, name, []) or [])}


def section_state(
    session: Session,
    name: str,
    raw: dict[str, str] | None = None,
    error: str | None = None,
    message: str | None = None,
) -> dict:
    """Everything a section template needs; `raw` is the rejected input to show again."""
    state = {
        "form": raw if raw is not None else section_form(session, name),
        "error": error,
        "message": message,
    }
    if name == "confidence":
        scale = valid_scale(get_setting(session, "confidence_scale", []))
        state["scale"] = sorted(scale, key=lambda r: -r["level"])
    if name == "steps":
        state["rows"] = step_rows(session)
    if name == "channel_view":
        state["weekdays"] = WEEKDAYS
    return state


def respond(
    request: Request,
    session: Session,
    name: str,
    status_code: int = 200,
    raw: dict[str, str] | None = None,
    error: str | None = None,
    message: str | None = None,
):
    """HTMX gets the section block only; a plain POST gets the whole page."""
    state = section_state(session, name, raw, error, message)
    if request.headers.get("hx-request") == "true":
        context = {"name": name, "s": state}
        return templates.TemplateResponse(
            request, "_settings_section.html", context, status_code=status_code
        )
    context = build_context(session)
    context["sections"][name] = state
    return templates.TemplateResponse(request, "settings.html", context, status_code=status_code)


def apply(
    request: Request,
    session: Session,
    name: str,
    raw: dict[str, str],
    parse: Callable[[], dict],
    after: Callable[[Session, dict], None] | None = None,
):
    """Validate, then save every setting in one transaction. Invalid input changes nothing.

    `after(session, updates)` runs after the settings are written, before the commit.
    """
    try:
        updates = parse()
    except ValueError as e:
        session.rollback()
        return respond(request, session, name, 400, raw=raw, error=str(e))
    for key, value in updates.items():
        set_setting(session, key, value)
    if after is not None:
        after(session, updates)
    session.commit()
    return respond(request, session, name, message="Сохранено.")


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, session: SessionDep):
    return templates.TemplateResponse(request, "settings.html", build_context(session))


@router.post("/settings/limits", response_class=HTMLResponse)
def save_limits(
    request: Request, session: SessionDep, limit: str = Form(""), reserve: str = Form("")
):
    raw = {"limit": limit, "reserve": reserve}
    return apply(request, session, "limits", raw, lambda: parse_limits(limit, reserve))


@router.post("/settings/digest-times", response_class=HTMLResponse)
def save_digest_times(request: Request, session: SessionDep, times: str = Form("")):
    return apply(
        request, session, "digest_times", {"times": times}, lambda: parse_digest_times(times)
    )


@router.post("/settings/confidence", response_class=HTMLResponse)
def save_confidence(
    request: Request,
    session: SessionDep,
    p0: str = Form(""),
    p1: str = Form(""),
    p2: str = Form(""),
    p3: str = Form(""),
    p4: str = Form(""),
    p5: str = Form(""),
    p6: str = Form(""),
):
    raw = {"p0": p0, "p1": p1, "p2": p2, "p3": p3, "p4": p4, "p5": p5, "p6": p6}
    scale = get_setting(session, "confidence_scale", [])
    return apply(
        request,
        session,
        "confidence",
        raw,
        lambda: parse_confidence(raw, scale),
        after=lambda s, updates: recompute_probabilities(s, updates["confidence_scale"]),
    )


@router.post("/settings/roles", response_class=HTMLResponse)
def save_roles(request: Request, session: SessionDep, text: str = Form("")):
    return apply(
        request, session, "roles", {"text": text}, lambda: {"roles": parse_lines(text, "Роли")}
    )


@router.post("/settings/schools", response_class=HTMLResponse)
def save_schools(request: Request, session: SessionDep, text: str = Form("")):
    return apply(
        request,
        session,
        "schools",
        {"text": text},
        lambda: {"schools": parse_lines(text, "Школы")},
    )


@router.post("/settings/sides", response_class=HTMLResponse)
def save_sides(request: Request, session: SessionDep, text: str = Form("")):
    return apply(
        request,
        session,
        "sides",
        {"text": text},
        lambda: {"sides": parse_lines(text, "Стороны")},
    )


@router.post("/settings/steps", response_class=HTMLResponse)
def save_steps(
    request: Request,
    session: SessionDep,
    enabled: Annotated[list[str], Form()] = [],  # noqa: B006 - FastAPI copies the default
):
    """Checked boxes arrive as the list `enabled` of keys; every other known key is switched off."""
    raw = {"enabled": enabled}
    return apply(
        request,
        session,
        "steps",
        raw,
        lambda: {key: key in enabled for key, _, _ in STEP_TOGGLES},
    )


@router.post("/settings/collection", response_class=HTMLResponse)
def save_collection(
    request: Request,
    session: SessionDep,
    poll: str = Form(""),
    concurrency: str = Form(""),
    pause: str = Form(""),
):
    raw = {"poll": poll, "concurrency": concurrency, "pause": pause}
    return apply(
        request, session, "collection", raw, lambda: parse_collection(poll, concurrency, pause)
    )


@router.post("/settings/channel-view", response_class=HTMLResponse)
def save_channel_view(
    request: Request, session: SessionDep, weekday: str = Form(""), time: str = Form("")
):
    raw = {"weekday": weekday, "time": time}
    return apply(request, session, "channel_view", raw, lambda: parse_channel_view(weekday, time))


@router.post("/settings/topics", response_class=HTMLResponse)
def save_topics(
    request: Request,
    session: SessionDep,
    code: Annotated[list[str], Form()] = [],  # noqa: B006 - FastAPI copies the default
    title: Annotated[list[str], Form()] = [],  # noqa: B006
    hint: Annotated[list[str], Form()] = [],  # noqa: B006
    new_code: str = Form(""),
    new_title: str = Form(""),
    new_hint: str = Form(""),
):
    """Existing topics arrive as parallel lists `code`/`title`/`hint`, matched by code."""
    current = load_topics(session)
    posted = {c: (t, h) for c, t, h in zip(code, title, hint, strict=False)}
    rows = []
    for topic in current:
        t, h = posted.get(topic["code"], (topic["title"], topic["hint"]))
        rows.append({"code": topic["code"], "title": t, "hint": h})
    raw = {"rows": rows, "new_code": new_code, "new_title": new_title, "new_hint": new_hint}
    return apply(request, session, "topics", raw, lambda: parse_topics(raw, current))
