"""Metrics section: list by groups, create/edit form, on/off switch, simple view with versions."""

import json
from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import (
    CHANNEL_IDLE_STATUSES,
    METRIC_STATUSES,
    METRIC_TYPES,
    Channel,
    Extraction,
    Metric,
    MetricRun,
    Post,
)
from core.db.settings import get_setting
from core.llm_gateway import BudgetExceeded, LLMError, PeakHoursDeferred
from core.llm_gateway.stats import estimate_cost
from core.metrics.aggregate import chartable, compare_channels, compare_chart
from core.metrics.only import METRIC_ONLY_BATCH, run_metric_only
from core.metrics.runs import count_pending, create_run
from core.metrics.store import create_metric, set_status, update_metric
from web.deps import LlmDep, SessionDep
from web.routes.llm import model_choices, trial_llm
from web.templating import format_metric_value, templates

NO_GROUP = "Без группы"

TYPE_LABELS = {
    "number": "число",
    "scale": "шкала",
    "boolean": "да / нет",
    "choice": "выбор из списка",
    "text": "текст",
    "list": "список",
}
TYPE_HINTS = {
    "number": 'Необязательные границы: {"min": 0, "max": 100}. Пустой объект — без границ.',
    "scale": 'Целые числа, оба параметра обязательны: {"min": -2, "max": 2}.',
    "boolean": "Параметров нет: {}.",
    "choice": 'Список вариантов: {"options": ["факты", "мнение"]}.',
    "text": "Параметров нет: {}.",
    "list": "Параметров нет: {}.",
}
STATUS_LABELS = {"draft": "черновик", "active": "включена", "off": "выключена"}

router = APIRouter()


# --- Pure helpers ---


def scope_label(applies_to: dict | None) -> str:
    """Short text of the "where to count" scope: все каналы / роли: … / каналы: N."""
    scope = applies_to or {"all": True}
    if "roles" in scope:
        return "роли: " + ", ".join(scope["roles"])
    if "channel_ids" in scope:
        return f"каналы: {len(scope['channel_ids'])}"
    return "все каналы"


def parse_params(raw: str) -> dict:
    """Params textarea -> dict. Empty text means {}. ValueError with a Russian message."""
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
    except ValueError as e:
        raise ValueError(f"Параметры: некорректный JSON ({e}).") from None
    if not isinstance(value, dict):
        raise ValueError("Параметры должны быть объектом JSON, например {}.")
    return value


def build_applies_to(scope: str, roles: list[str], channels: list[str]) -> dict:
    """Radio + checkboxes of the form -> applies_to structure. ValueError if nothing chosen."""
    if scope == "roles":
        if not roles:
            raise ValueError("Выберите хотя бы одну роль или смените «Где считать».")
        return {"roles": roles}
    if scope == "channels":
        if not channels:
            raise ValueError("Выберите хотя бы один канал или смените «Где считать».")
        try:
            return {"channel_ids": [int(c) for c in channels]}
        except ValueError:
            raise ValueError("Некорректный id канала.") from None
    return {"all": True}


def split_scope(applies_to: dict | None) -> tuple[str, list[str], list[int]]:
    scope = applies_to or {"all": True}
    if "roles" in scope:
        return "roles", list(scope["roles"]), []
    if "channel_ids" in scope:
        return "channels", [], list(scope["channel_ids"])
    return "all", [], []


def group_metrics(metrics: list[Metric]) -> list[tuple[str, list[Metric]]]:
    """Groups by group_name (alphabetical), the metrics without a group last."""
    groups: dict[str, list[Metric]] = {}
    for m in sorted(metrics, key=lambda x: (x.name.lower(), x.id)):
        groups.setdefault(m.group_name or NO_GROUP, []).append(m)
    names = sorted(groups, key=lambda g: (g == NO_GROUP, g.lower()))
    return [(g, groups[g]) for g in names]


def history_view(metric: Metric) -> list[dict]:
    """Versions of a metric, newest first: the current one and the saved previous ones."""
    rows = [
        {
            "version": metric.version,
            "instruction": metric.instruction,
            "type": metric.type,
            "params": metric.params or {},
            "changed_at": metric.updated_at,
            "current": True,
        }
    ]
    for item in reversed(metric.history or []):
        try:
            changed_at = datetime.fromisoformat(item.get("changed_at", ""))
        except ValueError:
            changed_at = None
        rows.append(
            {
                "version": item.get("version"),
                "instruction": item.get("instruction", ""),
                "type": item.get("type", ""),
                "params": item.get("params") or {},
                "changed_at": changed_at,
                "current": False,
            }
        )
    return rows


# --- Rendering ---


def _get_metric(session: Session, metric_id: int) -> Metric:
    metric = session.get(Metric, metric_id)
    if metric is None:
        raise HTTPException(status_code=404, detail="Метрика не найдена")
    return metric


def _form_from_metric(metric: Metric) -> dict:
    scope, roles, channels = split_scope(metric.applies_to)
    return {
        "name": metric.name,
        "code": metric.code,
        "instruction": metric.instruction,
        "type": metric.type,
        "params": json.dumps(metric.params or {}, ensure_ascii=False),
        "scope": scope,
        "roles": roles,
        "channels": [str(c) for c in channels],
        "group": metric.group_name or "",
    }


def _empty_form() -> dict:
    return {
        "name": "",
        "code": "",
        "instruction": "",
        "type": "number",
        "params": "{}",
        "scope": "all",
        "roles": [],
        "channels": [],
        "group": "",
    }


def _render_form(
    request: Request,
    session: Session,
    metric: Metric | None,
    form: dict,
    status_code: int = 200,
    error: str | None = None,
):
    roles = [r for r in (get_setting(session, "roles", []) or []) if isinstance(r, str)]
    for r in form["roles"]:  # a role removed from the settings stays visible while chosen
        if r not in roles:
            roles.append(r)
    channels = list(
        session.scalars(
            select(Channel).where(Channel.status != "rejected").order_by(Channel.title, Channel.id)
        )
    )
    context = {
        "metric": metric,
        "form": form,
        "error": error,
        "types": [(t, TYPE_LABELS[t]) for t in METRIC_TYPES],
        "type_hints": TYPE_HINTS,
        "roles": roles,
        "channels": channels,
        "groups": sorted({g for g in session.scalars(select(Metric.group_name)) if g}),
    }
    return templates.TemplateResponse(request, "metric_form.html", context, status_code=status_code)


def _row_context(metric: Metric) -> dict:
    return {
        "m": metric,
        "where": scope_label(metric.applies_to),
        "status_labels": STATUS_LABELS,
        "type_labels": TYPE_LABELS,
    }


# --- Routes ---


@router.get("/metrics", response_class=HTMLResponse)
def metrics_page(request: Request, session: SessionDep):
    metrics = list(session.scalars(select(Metric)))
    context = {
        "groups": group_metrics(metrics),
        "type_labels": TYPE_LABELS,
        "scope_label": scope_label,
        "status_labels": STATUS_LABELS,
    }
    return templates.TemplateResponse(request, "metrics.html", context)


@router.get("/metrics/new", response_class=HTMLResponse)
def new_metric_form(request: Request, session: SessionDep):
    return _render_form(request, session, None, _empty_form())


@router.post("/metrics", response_class=HTMLResponse)
def create(
    request: Request,
    session: SessionDep,
    name: str = Form(""),
    code: str = Form(""),
    instruction: str = Form(""),
    type: str = Form(""),  # noqa: A002 - form field name
    params: str = Form(""),
    scope: str = Form("all"),
    roles: Annotated[list[str] | None, Form()] = None,
    channels: Annotated[list[str] | None, Form()] = None,
    group: str = Form(""),
):
    form = {
        "name": name,
        "code": code.strip(),
        "instruction": instruction,
        "type": type,
        "params": params,
        "scope": scope,
        "roles": roles or [],
        "channels": channels or [],
        "group": group,
    }
    try:
        metric = create_metric(
            session,
            code=code.strip(),
            name=name,
            instruction=instruction,
            type=type,
            params=parse_params(params),
            applies_to=build_applies_to(scope, roles or [], channels or []),
            group_name=group,
        )
        session.commit()
    except ValueError as e:
        session.rollback()
        return _render_form(request, session, None, form, 400, str(e))
    return RedirectResponse(f"/metrics/{metric.id}", status_code=303)


@router.get("/metrics/{metric_id}/edit", response_class=HTMLResponse)
def edit_metric_form(request: Request, session: SessionDep, metric_id: int):
    metric = _get_metric(session, metric_id)
    return _render_form(request, session, metric, _form_from_metric(metric))


@router.post("/metrics/{metric_id}", response_class=HTMLResponse)
def edit_metric(
    request: Request,
    session: SessionDep,
    metric_id: int,
    name: str = Form(""),
    instruction: str = Form(""),
    type: str = Form(""),  # noqa: A002 - form field name
    params: str = Form(""),
    scope: str = Form("all"),
    roles: Annotated[list[str] | None, Form()] = None,
    channels: Annotated[list[str] | None, Form()] = None,
    group: str = Form(""),
):
    metric = _get_metric(session, metric_id)
    form = {
        "name": name,
        "code": metric.code,
        "instruction": instruction,
        "type": type,
        "params": params,
        "scope": scope,
        "roles": roles or [],
        "channels": channels or [],
        "group": group,
    }
    try:
        update_metric(
            session,
            metric,
            name=name,
            instruction=instruction,
            type=type,
            params=parse_params(params),
            applies_to=build_applies_to(scope, roles or [], channels or []),
            group_name=group,
        )
        session.commit()
    except ValueError as e:
        session.rollback()
        return _render_form(request, session, metric, form, 400, str(e))
    return RedirectResponse(f"/metrics/{metric.id}", status_code=303)


@router.post("/metrics/{metric_id}/status", response_class=HTMLResponse)
def change_status(request: Request, session: SessionDep, metric_id: int, status: str = Form("")):
    metric = _get_metric(session, metric_id)
    if status not in METRIC_STATUSES:
        raise HTTPException(status_code=400, detail="Неизвестный статус метрики")
    set_status(session, metric, status)
    session.commit()
    if request.headers.get("hx-request") == "true":
        return templates.TemplateResponse(request, "_metric_row.html", _row_context(metric))
    return RedirectResponse("/metrics", status_code=303)


def compare_value_text(metric_type: str, row: dict) -> str:
    """The "value" cell of the comparison table: average, percent or a short distribution."""
    if metric_type in ("number", "scale"):
        return format_metric_value(round(float(row["avg"]), 2), "number")
    if metric_type == "boolean":
        return f"{row['share'] * 100:.0f}% «да»"
    if metric_type == "choice":
        parts = [(o, s) for o, s in row["shares"].items() if s > 0]
        parts.sort(key=lambda kv: -kv[1])
        return ", ".join(f"{o} {s * 100:.0f}%" for o, s in parts)
    items = sorted(row["counts"].items(), key=lambda kv: (-kv[1], kv[0]))
    return ", ".join(f"{i} ×{c}" for i, c in items)


def parse_date(raw: str | None, label: str) -> date | None:
    """GET parameter YYYY-MM-DD -> date; empty -> None. ValueError with a Russian message."""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"Дата «{label}» должна быть в формате ГГГГ-ММ-ДД.") from None


def _compare_context(
    session: Session, metric: Metric, date_from: str | None, date_to: str | None
) -> dict:
    """Channel comparison for the metric page; `compare_error` is set for a bad period."""
    context: dict = {
        "compare_from": (date_from or "").strip(),
        "compare_to": (date_to or "").strip(),
        "compare_rows": [],
        "compare_chart": None,
        "compare_error": None,
        "compare_text": not chartable(metric.type),
    }
    try:
        start, end = parse_date(date_from, "с"), parse_date(date_to, "по")
        if start and end and start > end:
            raise ValueError("Дата «с» позже даты «по».")
    except ValueError as e:
        context["compare_error"] = str(e)
        return context
    rows = compare_channels(session, metric, start, end)
    for row in rows:
        row["text"] = compare_value_text(metric.type, row)
    context["compare_rows"] = rows
    context["compare_chart"] = compare_chart(metric, rows)
    return context


@router.get("/metrics/{metric_id}", response_class=HTMLResponse)
def metric_page(
    request: Request,
    session: SessionDep,
    metric_id: int,
    date_from: str | None = None,
    date_to: str | None = None,
):
    metric = _get_metric(session, metric_id)
    compare = _compare_context(session, metric, date_from, date_to)
    context = {
        **_row_context(metric),
        "versions": history_view(metric),
        "params_json": json.dumps(metric.params or {}, ensure_ascii=False),
        **_trial_context(session, metric, None, "last10", view="form"),
        **compare,
    }
    if metric.status == "active":
        context |= _runs_context(
            session, metric, "section", **_estimate_context(session, metric, [], None)
        )
    status_code = 400 if compare["compare_error"] else 200
    return templates.TemplateResponse(request, "metric.html", context, status_code=status_code)


# --- Trial run (metric-only on a sample of posts; nothing is saved to metric_values) ---

TRIAL_MODES = {
    "last10": "10 последних постов",
    "review": "посты с отметкой review (до 20)",
}
TRIAL_LAST = 10
POST_PREVIEW = 80


def plural_posts(n: int) -> str:
    """'1 пост', '2 поста', '5 постов'."""
    if n % 100 in range(11, 15):
        word = "постов"
    elif n % 10 == 1:
        word = "пост"
    elif n % 10 in (2, 3, 4):
        word = "поста"
    else:
        word = "постов"
    return f"{n} {word}"


def trial_posts(session: Session, channel_id: int, mode: str) -> list[Post]:
    """The sample: the last 10 processed posts, or posts whose current extraction has a review."""
    if mode == "review":
        query = (
            select(Post)
            .join(Extraction, (Extraction.post_id == Post.id) & Extraction.is_current)
            .where(Post.channel_id == channel_id, Extraction.review.is_not(None))
            .order_by(Post.date.desc(), Post.id.desc())
            .limit(METRIC_ONLY_BATCH)
        )
    else:
        query = (
            select(Post)
            .where(Post.channel_id == channel_id, Post.status == "done")
            .order_by(Post.date.desc(), Post.id.desc())
            .limit(TRIAL_LAST)
        )
    return list(session.scalars(query))


def _trial_channels(session: Session) -> list[Channel]:
    return list(
        session.scalars(
            select(Channel).where(Channel.status != "rejected").order_by(Channel.title, Channel.id)
        )
    )


def _trial_context(
    session: Session, metric: Metric, channel_id: int | None, mode: str, **extra: object
) -> dict:
    channels = _trial_channels(session)
    if channel_id is None and channels:
        channel_id = channels[0].id
    n_posts = len(trial_posts(session, channel_id, mode)) if channel_id is not None else 0
    models, assigned = model_choices(session, "metric_trial")
    return {
        "m": metric,
        "channels": channels,
        "channel_id": channel_id,
        "modes": TRIAL_MODES,
        "mode": mode,
        "n_posts": n_posts,
        "n_posts_text": plural_posts(n_posts),
        "models": models,
        "model_selected": assigned,
        # the price is for the assigned model: the select does not recalculate it (no JS)
        "estimate": estimate_cost(session, "metric_trial", n_posts, model_id=assigned),
        **extra,
    }


def _render_trial(
    request: Request, session: Session, metric: Metric, view: str, channel_id, mode, **extra
):
    context = _trial_context(session, metric, channel_id, mode, view=view, **extra)
    status_code = 400 if extra.get("error") else 200
    return templates.TemplateResponse(
        request, "_metric_trial.html", context, status_code=status_code
    )


def _check_mode(mode: str) -> str:
    if mode not in TRIAL_MODES:
        raise HTTPException(status_code=400, detail="Неизвестный режим выборки")
    return mode


@router.get("/metrics/{metric_id}/trial/estimate", response_class=HTMLResponse)
def trial_estimate(
    request: Request,
    session: SessionDep,
    metric_id: int,
    channel_id: int | None = None,
    mode: str = "last10",
):
    """The "Запустить" button with the price for the chosen sample (HTMX fragment)."""
    metric = _get_metric(session, metric_id)
    return _render_trial(request, session, metric, "button", channel_id, _check_mode(mode))


@router.post("/metrics/{metric_id}/trial", response_class=HTMLResponse)
def trial_run(
    request: Request,
    session: SessionDep,
    llm: LlmDep,
    metric_id: int,
    channel_id: int | None = Form(None),
    mode: str = Form("last10"),
    model_id: str = Form(""),
):
    """Run the metric on the sample synchronously; the result is a table, nothing is saved."""
    metric = _get_metric(session, metric_id)
    _check_mode(mode)

    def fail(text: str):
        session.rollback()
        return _render_trial(request, session, metric, "result", channel_id, mode, error=text)

    try:
        llm, model = trial_llm(session, llm, model_id, "metric_trial")
    except LLMError as e:
        return fail(str(e))
    channel = session.get(Channel, channel_id) if channel_id is not None else None
    if channel is None:
        return fail("Выберите канал.")
    posts = trial_posts(session, channel.id, mode)
    if not posts:
        return fail("Нет подходящих постов.")
    try:
        result = run_metric_only(session, metric, posts, "daily", "metric_trial", llm=llm)
    except BudgetExceeded:
        return fail("Месячный лимит расходов на LLM исчерпан.")
    except PeakHoursDeferred:
        return fail("Сейчас часы пик: вызов отложен, попробуйте позже.")
    except LLMError as e:
        return fail(f"Ошибка обращения к LLM: {e}")
    except LookupError:
        return fail("Нет активного промпта metric_only.")
    rows = [
        {"post": post, "value": format_metric_value(result.values.get(post.id), metric.type)}
        for post in posts
    ]
    return _render_trial(
        request,
        session,
        metric,
        "result",
        channel.id,
        mode,
        rows=rows,
        cost=result.cost_usd,
        dropped=result.dropped,
        preview=POST_PREVIEW,
        model=model,
    )


# --- Recompute over history (`metric_runs`: a worker step does the work, the admin only queues) ---

RUN_STATUS_LABELS = {
    "pending": "ожидает",
    "running": "идёт",
    "done": "готово",
    "stopped": "остановлено",
}
ACTIVE_RUN_STATUSES = ("pending", "running")
RUNS_SHOWN = 20


def progress_percent(done: int, total: int, status: str) -> int:
    """Progress in whole percent, 0..100. A finished run is always 100% (`done` counts sent posts
    and may differ from `total`); no division by 0."""
    if status == "done":
        return 100
    if total <= 0:
        return 0
    return max(0, min(100, int(done * 100 / total)))


def run_rows(session: Session, runs: list[MetricRun]) -> list[dict]:
    """Rows of the runs table: channel names, progress and the stop flag."""
    ids = {int(i) for run in runs for i in (run.channel_ids or [])}
    names: dict[int, str] = {}
    if ids:
        for ch in session.scalars(select(Channel).where(Channel.id.in_(ids))):
            names[ch.id] = ch.title or ch.username or str(ch.id)
    rows = []
    for run in runs:
        channel_ids = run.channel_ids or []
        rows.append(
            {
                "run": run,
                "channels": ", ".join(names.get(int(i), f"№{i}") for i in channel_ids)
                if channel_ids
                else "все",
                "since": run.since.strftime("%d.%m.%Y") if run.since else "вся история",
                "status": RUN_STATUS_LABELS.get(run.status, run.status),
                "percent": progress_percent(run.done, run.total, run.status),
                "can_stop": run.status in ACTIVE_RUN_STATUSES,
            }
        )
    return rows


def parse_run_channels(raw: list[str] | None) -> list[int]:
    try:
        return [int(c) for c in (raw or [])]
    except ValueError:
        raise ValueError("Некорректный id канала.") from None


def _run_channels(session: Session) -> list[Channel]:
    """Channels of the recompute form: idle ones (`CHANNEL_IDLE_STATUSES`) are never recomputed."""
    return list(
        session.scalars(
            select(Channel)
            .where(Channel.status.notin_(CHANNEL_IDLE_STATUSES))
            .order_by(Channel.title, Channel.id)
        )
    )


def _runs_context(session: Session, metric: Metric, view: str, **extra: object) -> dict:
    runs = list(
        session.scalars(
            select(MetricRun)
            .where(MetricRun.metric_id == metric.id)
            .order_by(MetricRun.id.desc())
            .limit(RUNS_SHOWN)
        )
    )
    return {
        "m": metric,
        "runs_view": view,
        "run_rows": run_rows(session, runs),
        "polling": any(r.status in ACTIVE_RUN_STATUSES for r in runs),
        "run_channels": _run_channels(session),
        "run_since": "",
        "run_selected": [],
        **extra,
    }


def _estimate_context(
    session: Session, metric: Metric, channels: list[int], since_raw: str | None
) -> dict:
    """Number of posts and price of a recompute; ValueError with a Russian message."""
    if metric.status != "active":
        raise ValueError("Метрика не включена")
    since = parse_date(since_raw, "с")
    n_posts = count_pending(session, metric, channels, since)
    return {
        "run_n_posts": n_posts,
        "run_n_text": plural_posts(n_posts),
        "run_estimate": estimate_cost(session, "metric_run", n_posts),
    }


def _render_runs(request: Request, session: Session, metric: Metric, view: str, **extra):
    context = _runs_context(session, metric, view, **extra)
    status_code = 400 if extra.get("error") else 200
    return templates.TemplateResponse(
        request, "_metric_runs.html", context, status_code=status_code
    )


@router.get("/metrics/{metric_id}/runs", response_class=HTMLResponse)
def runs_list(request: Request, session: SessionDep, metric_id: int):
    """The runs table (HTMX polling every 5 seconds while a run is working)."""
    return _render_runs(request, session, _get_metric(session, metric_id), "list")


@router.get("/metrics/{metric_id}/runs/estimate", response_class=HTMLResponse)
def runs_estimate(
    request: Request,
    session: SessionDep,
    metric_id: int,
    channels: Annotated[list[str] | None, Query()] = None,
    since: str | None = None,
):
    """Step 1: how many posts and how much it costs (HTMX fragment with the confirm button)."""
    metric = _get_metric(session, metric_id)
    try:
        estimate = _estimate_context(session, metric, parse_run_channels(channels), since)
    except ValueError as e:
        return _render_runs(request, session, metric, "confirm", error=str(e))
    return _render_runs(request, session, metric, "confirm", **estimate)


@router.post("/metrics/{metric_id}/runs", response_class=HTMLResponse)
def runs_create(
    request: Request,
    session: SessionDep,
    metric_id: int,
    channels: Annotated[list[str] | None, Form()] = None,
    since: str = Form(""),
):
    """Step 2: queue the run (the worker does the work, no LLM call here)."""
    metric = _get_metric(session, metric_id)
    try:
        ids = parse_run_channels(channels)
        estimate = _estimate_context(session, metric, ids, since)
        if estimate["run_n_posts"] == 0:
            raise ValueError("Нечего считать: у всех подходящих постов уже есть значение.")
        create_run(session, metric, ids, parse_date(since, "с"))
        session.commit()
    except ValueError as e:
        session.rollback()
        return _render_runs(request, session, metric, "list", error=str(e))
    return _render_runs(request, session, metric, "list")


@router.post("/metrics/{metric_id}/runs/{run_id}/stop", response_class=HTMLResponse)
def runs_stop(request: Request, session: SessionDep, metric_id: int, run_id: int):
    """Stop a pending/running run; the worker checks the status before every batch."""
    metric = _get_metric(session, metric_id)
    run = session.get(MetricRun, run_id)
    if run is None or run.metric_id != metric.id:
        raise HTTPException(status_code=404, detail="Запуск не найден")
    if run.status in ACTIVE_RUN_STATUSES:
        run.status = "stopped"
        session.commit()
    return _render_runs(request, session, metric, "list")
