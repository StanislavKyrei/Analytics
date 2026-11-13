"""Costs and settings page: LLM spending, budget left, recent calls (view only)."""

import math
import re
from collections.abc import Callable
from datetime import UTC, datetime

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from core import worker_status
from core.alerts import DISK_FREE_MIN_PCT
from core.db.models import LlmUsage
from core.db.settings import get_setting, set_setting
from core.llm_gateway.stats import (
    avg_cost_per_item,
    cache_share,
    month_spent,
    spent_by_day,
    spent_by_purpose,
)
from web.deps import SessionDep
from web.templating import templates

CALLS_LIMIT = 50
# Upper bound of the monthly LLM limit accepted by the form; raise it here, not in the form.
MAX_MONTHLY_LIMIT_USD = 100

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


CHECKLIST = "docs/CHECKLIST.md"

# Hints for what is not set / not working. DeepSeek is configured in `.env` (the checklist is
# named by path: the admin does not serve repository files); Telegram, the bot and the chats live
# in the database and are set up in the developer section. Secret values are never shown.
DEV_SECTION = "в разделе «Разработчик» (/dev)"
TELEGRAM_HINTS = {
    "no_account": f"Добавьте аккаунт и сделайте его активным {DEV_SECTION}",
    "not_authorized": f"Аккаунт не авторизован: войдите заново {DEV_SECTION}",
    "secret_unreadable": f"Секрет не читается: введите данные заново {DEV_SECTION}",
}
DEEPSEEK_HINTS = {
    "no_key": f"Заполните DEEPSEEK_API_KEY в .env — см. {CHECKLIST}",
    "rejected": f"Проверьте DEEPSEEK_API_KEY в .env: ключ не принят — см. {CHECKLIST}",
}
FLAG_ROWS = (
    ("bot", "Бот"),
    ("urgent_chat", "Срочные уведомления"),
    ("digest_chat", "Уведомление о сводке"),
    ("publish_chat", "Канал публикации"),
)
FLAG_HINT = f"Настройте {DEV_SECTION}"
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
            "label": "DeepSeek",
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


# --- Section state for the templates ---

SECTIONS = ("limits", "prices", "peak", "digest_times", "confidence", "roles", "schools")
PRICE_FIELDS = (
    ("input", "Вход"),
    ("input_cached", "Вход из кеша"),
    ("output", "Выход"),
    ("peak_multiplier", "Множитель в пик"),
)
MAX_ITEM_LENGTH = 100


def section_form(session: Session, name: str) -> dict:
    """Current values of a section as the strings shown in its form."""
    if name == "limits":
        return {
            "limit": fmt_num(float(get_setting(session, "monthly_limit_usd", 20))),
            "reserve": fmt_num(float(get_setting(session, "reserve_usd", 8))),
        }
    if name == "prices":
        prices = get_setting(session, "llm_prices", {})
        if not isinstance(prices, dict):
            prices = {}
        # A missing key shows 0 (as before); a broken value shows an empty field.
        return {
            key: fmt_num(float(prices.get(key, 0))) if is_number(prices.get(key, 0)) else ""
            for key, _ in PRICE_FIELDS
        }
    if name == "peak":
        hours = get_setting(session, "peak_hours_utc", [])
        if not isinstance(hours, list):
            hours = []
        pairs = [
            h
            for h in hours
            if isinstance(h, list | tuple) and len(h) == 2 and all(map(is_number, h))
        ]
        return {"hours": ", ".join(f"{fmt_num(a)}-{fmt_num(b)}" for a, b in pairs)}
    if name == "digest_times":
        return {"times": ", ".join(get_setting(session, "digest_times", []) or [])}
    if name == "confidence":
        scale = valid_scale(get_setting(session, "confidence_scale", []))
        return {f"p{row['level']}": fmt_num(float(row["probability"])) for row in scale}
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
):
    """Validate, then save every setting in one transaction. Invalid input changes nothing."""
    try:
        updates = parse()
    except ValueError as e:
        session.rollback()
        return respond(request, session, name, 400, raw=raw, error=str(e))
    for key, value in updates.items():
        set_setting(session, key, value)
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


@router.post("/settings/prices", response_class=HTMLResponse)
def save_prices(
    request: Request,
    session: SessionDep,
    input: str = Form(""),
    input_cached: str = Form(""),
    output: str = Form(""),
    peak_multiplier: str = Form(""),
):
    raw = {
        "input": input,
        "input_cached": input_cached,
        "output": output,
        "peak_multiplier": peak_multiplier,
    }
    return apply(request, session, "prices", raw, lambda: parse_prices(raw))


@router.post("/settings/peak", response_class=HTMLResponse)
def save_peak(request: Request, session: SessionDep, hours: str = Form("")):
    return apply(request, session, "peak", {"hours": hours}, lambda: parse_peak_hours(hours))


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
    return apply(request, session, "confidence", raw, lambda: parse_confidence(raw, scale))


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
