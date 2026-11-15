"""Post extraction block: view, review marks and synchronous re-extraction (HTMX fragments).

The block is rendered by `_extraction.html` into `#extraction-<post id>`. Errors are answered
with HTTP 400 and a Russian message inside the block (HTMX swaps a 400, see base.html), so a
failed LLM call never breaks the page.
"""

import logging

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import (
    EXTRACTION_REVIEWS,
    Extraction,
    Forecast,
    GoldItem,
    Metric,
    MetricValue,
    Post,
)
from core.extraction.run import ExtractionFailed, extract_posts, save_results
from core.extraction.step import _mark_error
from core.llm_gateway import BudgetExceeded, LLMError, LLMRejected, PeakHoursDeferred
from core.llm_gateway.stats import estimate_cost
from web.deps import LlmDep, SessionDep
from web.templating import templates

log = logging.getLogger(__name__)

COMMENT_LIMIT = 1000

router = APIRouter()

KIND_LABELS = {
    "fact": "факт",
    "opinion": "мнение",
    "rumor": "слух",
    "insider": "инсайд",
    "forecast": "прогноз",
    "need": "потребность",
}
ORIGIN_LABELS = {
    "own": "автор",
    "named_source": "названный источник",
    "anonymous_source": "анонимный источник",
    "rumor": "слух",
}
STATUS_HINTS = {
    "new": "Пост ещё не обработан: он ждёт воркера.",
    "error": "Извлечение не удалось. Можно извлечь заново.",
    "skipped": "Пост пропущен без разбора (предфильтр: реклама или слишком короткий текст).",
    "done": "Извлечение не найдено.",
}


def _get_post(session: Session, post_id: int) -> Post:
    post = session.get(Post, post_id)
    if post is None:
        raise HTTPException(404, "Пост не найден")
    return post


def _current(session: Session, post_id: int) -> Extraction | None:
    return session.scalar(
        select(Extraction).where(Extraction.post_id == post_id, Extraction.is_current)
    )


def _render_block(
    request: Request,
    session: Session,
    post: Post,
    *,
    status_code: int = 200,
    message: str | None = None,
    error: str | None = None,
):
    extraction = _current(session, post.id)
    probabilities: dict[str, float | None] = {}
    if extraction is not None:
        # Probabilities were fixed when the extraction was saved: read them, do not recompute.
        probabilities = dict(
            session.execute(
                select(Forecast.claim_local_id, Forecast.probability).where(
                    Forecast.extraction_id == extraction.id
                )
            ).all()
        )
    # Values of the current version of each metric (from metric_values, not from data.metrics).
    metric_values = session.execute(
        select(Metric.name, Metric.type, MetricValue.value)
        .join(
            MetricValue,
            (MetricValue.metric_id == Metric.id) & (MetricValue.metric_version == Metric.version),
        )
        .where(MetricValue.post_id == post.id)
        .order_by(Metric.name, Metric.id)
    ).all()
    context = {
        "post": post,
        "ex": extraction,
        "gold_item_id": session.scalar(select(GoldItem.id).where(GoldItem.post_id == post.id)),
        "metric_values": metric_values,
        "data": (extraction.data if extraction else None) or {},
        "probabilities": probabilities,
        "kind_labels": KIND_LABELS,
        "origin_labels": ORIGIN_LABELS,
        "status_hint": STATUS_HINTS.get(post.status, ""),
        "can_reextract": post.status != "new",
        "estimate": estimate_cost(session, "extraction", 1),
        "comment_limit": COMMENT_LIMIT,
        "message": message,
        "error": error,
    }
    return templates.TemplateResponse(request, "_extraction.html", context, status_code=status_code)


@router.get("/posts/{post_id}/extraction", response_class=HTMLResponse)
def post_extraction(request: Request, post_id: int, session: SessionDep):
    return _render_block(request, session, _get_post(session, post_id))


@router.post("/posts/{post_id}/review", response_class=HTMLResponse)
def post_review(
    request: Request,
    post_id: int,
    session: SessionDep,
    review: str = Form(""),
    comment: str = Form(""),
):
    """Mark the current extraction: 'ok' or 'wrong' (with an optional comment)."""
    post = _get_post(session, post_id)
    extraction = _current(session, post_id)
    if extraction is None:
        raise HTTPException(404, "У поста нет извлечения")
    comment = comment.strip()
    if review not in EXTRACTION_REVIEWS:
        return _render_block(request, session, post, status_code=400, error="Неизвестная отметка.")
    if len(comment) > COMMENT_LIMIT:
        return _render_block(
            request,
            session,
            post,
            status_code=400,
            error=f"Комментарий длиннее {COMMENT_LIMIT} символов.",
        )
    extraction.review = review
    extraction.review_note = comment or None if review == "wrong" else None
    session.commit()
    return _render_block(request, session, post, message="Отметка сохранена.")


@router.post("/posts/{post_id}/reextract", response_class=HTMLResponse)
def post_reextract(request: Request, post_id: int, session: SessionDep, llm: LlmDep):
    """Extract the post again with the active prompt (synchronously, priority daily)."""
    post = _get_post(session, post_id)

    def fail(text: str):
        session.rollback()
        return _render_block(request, session, post, status_code=400, error=text)

    try:
        # The LLM call goes first: the gateway commits the session after writing llm_usage.
        batch = extract_posts(session, [post], "daily", "extraction", llm=llm)
        save_results(session, batch)  # a post in `batch.failed` becomes `error` with the reason
        session.commit()
    except BudgetExceeded:
        return fail("Месячный лимит расходов на LLM исчерпан.")
    except PeakHoursDeferred:
        return fail("Сейчас часы пик: вызов отложен, попробуйте позже.")
    except ExtractionFailed as e:
        return fail(f"Модель ответила неверно дважды подряд: {e}")
    except LLMRejected as e:
        # the API refused this very post: remember the reason, the post stays in `error`
        session.rollback()
        _mark_error(session, [post], str(e))
        session.commit()
        session.refresh(post)
        return _render_block(request, session, post, status_code=400, error=str(e))
    except LLMError as e:
        return fail(f"Ошибка обращения к LLM: {e}")
    except LookupError:
        return fail("Нет активного промпта извлечения.")
    session.refresh(post)
    if post.id in batch.failed:
        return _render_block(request, session, post, status_code=400, error=batch.failed[post.id])
    return _render_block(request, session, post, message="Пост извлечён заново.")
