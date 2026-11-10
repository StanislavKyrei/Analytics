"""Prompts section: versions per kind, view the text, new version, make a version active."""

from collections.abc import Sequence

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core.db.models import PROMPT_KINDS, Channel, Extraction, Post, Prompt
from core.extraction.run import ExtractionFailed, ExtractionItem, extract_posts
from core.extraction.step import BATCH_SIZE
from core.llm_gateway import BudgetExceeded, LLMError, PeakHoursDeferred
from core.llm_gateway.stats import estimate_cost, version_stats
from core.prompts import activate, create_version, list_versions
from web.deps import LlmDep, SessionDep
from web.routes.metrics import plural_posts
from web.templating import templates

KIND_LABELS = {
    "extraction": "Извлечение",
    "metric_only": "Только метрика",
    "digest": "Сводка",
    "channel_quick": "Быстрый анализ канала",
    "profile": "Профиль канала",
    "draft": "Черновик поста",
}

router = APIRouter()


# --- Pure helpers ---
# `share_label` is registered as a template global below.


def kind_label(kind: str) -> str:
    return KIND_LABELS.get(kind, kind)


def share_label(share: float | None) -> str:
    """Quote share 0..1 -> '97%'; no extractions -> '—'."""
    return "—" if share is None else f"{share * 100:.0f}%"


templates.env.globals["share_label"] = share_label


def build_section(session: Session, kind: str, stats: dict[int, dict] | None = None) -> dict:
    """One kind for the page: all its versions (newest first) with the extraction stats."""
    if stats is None:
        stats = extraction_stats(session)
    versions = list_versions(session, kind)
    return {
        "kind": kind,
        "label": kind_label(kind),
        "versions": [{"prompt": p, "stats": stats.get(p.id)} for p in versions],
        "has_active": any(p.is_active for p in versions),
    }


def extraction_stats(session: Session) -> dict[int, dict]:
    """Quality stats of the extraction versions by prompt id (other kinds have none)."""
    return {row["prompt_id"]: row for row in version_stats(session)}


# --- Helpers with the database ---


def _check_kind(kind: str) -> str:
    if kind not in PROMPT_KINDS:
        raise HTTPException(status_code=404, detail="Тип промпта не найден")
    return kind


def _get_prompt(session: Session, prompt_id: int) -> Prompt:
    prompt = session.get(Prompt, prompt_id)
    if prompt is None:
        raise HTTPException(status_code=404, detail="Версия промпта не найдена")
    return prompt


def _active_text(session: Session, kind: str) -> str:
    for prompt in list_versions(session, kind):
        if prompt.is_active:
            return prompt.text
    return ""


def _render_form(
    request: Request,
    session: Session,
    kind: str,
    text: str,
    note: str,
    error: str | None = None,
    status_code: int = 200,
):
    context = {
        "kind": kind,
        "label": kind_label(kind),
        "form": {"text": text, "note": note},
        "error": error,
        "has_active": any(p.is_active for p in list_versions(session, kind)),
    }
    return templates.TemplateResponse(request, "prompt_form.html", context, status_code=status_code)


# --- Routes ---


@router.get("/prompts", response_class=HTMLResponse)
def prompts_page(request: Request, session: SessionDep):
    stats = extraction_stats(session)
    sections = [build_section(session, kind, stats) for kind in KIND_LABELS]
    return templates.TemplateResponse(request, "prompts.html", {"sections": sections})


@router.get("/prompts/{kind}/new", response_class=HTMLResponse)
def new_version_form(request: Request, session: SessionDep, kind: str):
    _check_kind(kind)
    return _render_form(request, session, kind, _active_text(session, kind), "")


@router.post("/prompts/{kind}", response_class=HTMLResponse)
def create_prompt_version(
    request: Request,
    session: SessionDep,
    kind: str,
    text: str = Form(""),
    note: str = Form(""),
):
    _check_kind(kind)
    if not text.strip():
        return _render_form(request, session, kind, text, note, "Введите текст промпта.", 400)
    try:
        prompt = create_version(session, kind, text, note)
        session.commit()
    except IntegrityError:
        session.rollback()
        error = "Версия с таким номером уже создана одновременно. Попробуйте ещё раз."
        return _render_form(request, session, kind, text, note, error, 400)
    return RedirectResponse(f"/prompts/{prompt.id}", status_code=303)


@router.get("/prompts/{prompt_id:int}", response_class=HTMLResponse)
def prompt_page(request: Request, session: SessionDep, prompt_id: int):
    prompt = _get_prompt(session, prompt_id)
    stats = extraction_stats(session).get(prompt.id) if prompt.kind == "extraction" else None
    context = {"prompt": prompt, "label": kind_label(prompt.kind), "stats": stats}
    if prompt.kind == "extraction":
        context.update(_trial_context(session, prompt, None, "last", view="form"))
    return templates.TemplateResponse(request, "prompt.html", context)


@router.post("/prompts/{prompt_id:int}/activate", response_class=HTMLResponse)
def activate_prompt(request: Request, session: SessionDep, prompt_id: int):
    _get_prompt(session, prompt_id)
    prompt = activate(session, prompt_id)
    session.commit()
    if request.headers.get("hx-request") == "true":
        section = build_section(session, prompt.kind)
        return templates.TemplateResponse(request, "_prompt_versions.html", {"s": section})
    return RedirectResponse("/prompts", status_code=303)


# --- Trial run of an extraction version (nothing is saved: no extractions, forecasts, metrics) ---

TRIAL_MODES = {
    "last": "последние посты канала (до 20)",
    "review": "посты с отметкой review (до 20)",
}
TRIAL_LIMIT = 20
POST_PREVIEW = 80


def trial_posts(session: Session, channel_id: int, mode: str) -> list[Post]:
    """The sample (up to 20 posts with text): the last processed posts of the channel, or
    posts whose current extraction has a review mark."""
    has_text = Post.text.is_not(None) & (Post.text != "")
    if mode == "review":
        query = (
            select(Post)
            .join(Extraction, (Extraction.post_id == Post.id) & Extraction.is_current)
            .where(Post.channel_id == channel_id, Extraction.review.is_not(None), has_text)
        )
    else:
        query = select(Post).where(Post.channel_id == channel_id, Post.status == "done", has_text)
    query = query.order_by(Post.date.desc(), Post.id.desc()).limit(TRIAL_LIMIT)
    return list(session.scalars(query))


def extraction_view(data: dict | None, share: float | None) -> dict | None:
    """An extraction dict -> what the trial table shows: summary, claims, forecasts, share."""
    if data is None:
        return None
    claims, forecasts = [], []
    for claim in data.get("claims") or []:
        row = {
            "kind": claim.get("kind"),
            "text": claim.get("text") or "",
            "quote_ok": bool(claim.get("quote_ok")),
        }
        if claim.get("kind") == "forecast":
            info = claim.get("forecast") or {}
            row["deadline"] = info.get("deadline_text") or info.get("deadline")
            row["confidence"] = claim.get("confidence")
            forecasts.append(row)
        else:
            claims.append(row)
    return {
        "skip": bool(data.get("skip")),
        "skip_reason": data.get("skip_reason"),
        "summary": data.get("summary") or "",
        "claims": claims,
        "forecasts": forecasts,
        "share": share,
    }


def average_share(shares: Sequence[float | None]) -> float | None:
    """Mean of the known quote shares; None if there is none."""
    known = [s for s in shares if s is not None]
    return sum(known) / len(known) if known else None


def _trial_channels(session: Session) -> list[Channel]:
    return list(
        session.scalars(
            select(Channel).where(Channel.status != "rejected").order_by(Channel.title, Channel.id)
        )
    )


def _trial_context(
    session: Session, prompt: Prompt, channel_id: int | None, mode: str, **extra: object
) -> dict:
    channels = _trial_channels(session)
    if channel_id is None and channels:
        channel_id = channels[0].id
    n_posts = len(trial_posts(session, channel_id, mode)) if channel_id is not None else 0
    return {
        "prompt": prompt,
        "channels": channels,
        "channel_id": channel_id,
        "modes": TRIAL_MODES,
        "mode": mode,
        "n_posts": n_posts,
        "n_posts_text": plural_posts(n_posts),
        "estimate": estimate_cost(session, "extraction_trial", n_posts),
        **extra,
    }


def _render_trial(
    request: Request,
    session: Session,
    prompt: Prompt,
    view: str,
    channel_id: int | None,
    mode: str,
    **extra,
):
    context = _trial_context(session, prompt, channel_id, mode, view=view, **extra)
    status_code = 400 if extra.get("error") else 200
    return templates.TemplateResponse(
        request, "_prompt_trial.html", context, status_code=status_code
    )


def _trial_prompt(session: Session, prompt_id: int) -> Prompt:
    prompt = _get_prompt(session, prompt_id)
    if prompt.kind != "extraction":
        raise HTTPException(status_code=400, detail="Пробный прогон есть только у извлечения")
    return prompt


def _check_mode(mode: str) -> str:
    if mode not in TRIAL_MODES:
        raise HTTPException(status_code=400, detail="Неизвестный режим выборки")
    return mode


def _current_extractions(session: Session, post_ids: list[int]) -> dict[int, Extraction]:
    rows = session.scalars(
        select(Extraction).where(Extraction.post_id.in_(post_ids), Extraction.is_current)
    )
    return {e.post_id: e for e in rows}


@router.get("/prompts/{prompt_id:int}/trial/estimate", response_class=HTMLResponse)
def trial_estimate(
    request: Request,
    session: SessionDep,
    prompt_id: int,
    channel_id: int | None = None,
    mode: str = "last",
):
    """The "Запустить" button with the price for the chosen sample (HTMX fragment)."""
    prompt = _trial_prompt(session, prompt_id)
    return _render_trial(request, session, prompt, "button", channel_id, _check_mode(mode))


@router.post("/prompts/{prompt_id:int}/trial", response_class=HTMLResponse)
def trial_run(
    request: Request,
    session: SessionDep,
    llm: LlmDep,
    prompt_id: int,
    channel_id: int | None = Form(None),
    mode: str = Form("last"),
):
    """Extract the sample with this version synchronously (batches of up to 8 posts) and show
    the saved current extraction next to the new one. Nothing is written.

    A batch with an unusable answer (ExtractionFailed) gets an error in its rows, the other
    batches go on. Budget, peak hours and gateway errors stop the run: if no batch was
    processed the answer is 400, otherwise the finished rows are shown (200) with a warning.
    Metrics are not requested (`metrics_block=""`): the trial compares the base extraction.
    """
    prompt = _trial_prompt(session, prompt_id)
    _check_mode(mode)

    def fail(text: str):
        session.rollback()
        return _render_trial(request, session, prompt, "result", channel_id, mode, error=text)

    channel = session.get(Channel, channel_id) if channel_id is not None else None
    if channel is None:
        return fail("Выберите канал.")
    posts = trial_posts(session, channel.id, mode)
    if not posts:
        return fail("Нет подходящих постов.")
    current = _current_extractions(session, [p.id for p in posts])

    new_items: dict[int, ExtractionItem] = {}
    failed: dict[int, str] = {}  # post id -> error text
    cost = 0.0
    warning = None
    processed = 0
    for start in range(0, len(posts), BATCH_SIZE):
        batch_posts = posts[start : start + BATCH_SIZE]
        try:
            batch = extract_posts(
                session,
                batch_posts,
                "daily",
                "extraction_trial",
                prompt=prompt,
                llm=llm,
                metrics_block="",
            )
        except ExtractionFailed as e:
            failed.update({p.id: f"Модель ответила неверно: {e}" for p in batch_posts})
            processed += len(batch_posts)
            continue
        except BudgetExceeded:
            warning = "Месячный лимит расходов на DeepSeek исчерпан."
        except PeakHoursDeferred:
            warning = "Сейчас часы пик: вызов отложен, попробуйте позже."
        except LLMError as e:
            warning = f"Ошибка обращения к DeepSeek: {e}"
        if warning:
            break
        cost += batch.cost_usd
        processed += len(batch_posts)
        new_items.update({item.post_id: item for item in batch.items})
    if warning and processed == 0:
        return fail(warning)

    rows = []
    for post in posts[:processed]:
        old = current.get(post.id)
        item = new_items.get(post.id)
        rows.append(
            {
                "post": post,
                "old": extraction_view(old.data, old.quote_ok_share) if old else None,
                "new": extraction_view(item.data, item.quote_ok_share) if item else None,
                "error": failed.get(post.id),
            }
        )
    totals = {
        "old_share": average_share([r["old"]["share"] for r in rows if r["old"]]),
        "new_share": average_share([r["new"]["share"] for r in rows if r["new"]]),
    }
    return _render_trial(
        request,
        session,
        prompt,
        "result",
        channel.id,
        mode,
        rows=rows,
        cost=cost,
        totals=totals,
        warning=warning,
        not_run=len(posts) - processed,
        preview=POST_PREVIEW,
    )
