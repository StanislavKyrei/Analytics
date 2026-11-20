"""Editorial section: drafts of channel posts made from digest stories.

Making a draft is a paid synchronous call. Publishing happens only by the explicit POST of the
"Опубликовать" button for an approved draft: there is no automatic publication. A draft stuck
in `publishing` is settled by the author with two buttons (`mark-published`, `back-to-approved`).
"""

from html import escape
from typing import Annotated, Any

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import Digest, Draft, TgTarget
from core.drafts import (
    MAX_TEXT,
    DraftFailed,
    DraftStateError,
    PublishError,
    StoryNotFound,
    approve,
    create_draft,
    publish,
    resolve_publishing,
    update_text,
)
from core.llm_gateway import BudgetExceeded, LLMError, PeakHoursDeferred
from core.telegram_setup import default_publish_target, publish_targets
from web.deps import LlmDep, SenderDep, SessionDep
from web.templating import templates

PAGE_SIZE = 50
PRIVATE_LINK = "t.me/c/"

STATUS_LABELS = {
    "draft": "черновик",
    "approved": "одобрен",
    "publishing": "публикуется",
    "published": "опубликован",
}

# Notices of the editor page are fixed texts chosen by a key (nothing from the URL is shown).
NOTICES = {
    "saved": "Текст сохранён.",
    "reverted": "Текст сохранён. Одобрение снято: черновик нужно одобрить заново.",
    "approved": "Черновик одобрен. Теперь его можно опубликовать.",
    "published": "Опубликовано в канал.",
    "marked_published": "Черновик отмечен опубликованным (номер сообщения неизвестен).",
    "returned": "Черновик возвращён в одобренные: его можно опубликовать снова.",
}

router = APIRouter()


def _fail(session: Session, text: str) -> HTMLResponse:
    session.rollback()
    return HTMLResponse(f'<p class="status fail">{escape(text)}</p>', status_code=400)


def _done(request: Request, url: str) -> Response:
    if request.headers.get("HX-Request"):
        return Response(status_code=200, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


def _get_draft(session: Session, draft_id: int) -> Draft:
    draft = session.get(Draft, draft_id)
    if draft is None:
        raise HTTPException(404, "Черновик не найден")
    return draft


def story_title(digest: Digest | None, story_key: str) -> str:
    """Title of the story in the digest; the key when the story is not found."""
    if digest is not None:
        for story in (digest.content or {}).get("stories") or []:
            if isinstance(story, dict) and story.get("key") == story_key:
                return story.get("title") or story_key
    return story_key


def target_label(target: TgTarget | None) -> str:
    """Caption of the publishing channel of a published draft; NULL target means it was deleted."""
    return target.title if target is not None else "канал удалён"


def draft_rows(session: Session, page: int) -> tuple[list[dict[str, Any]], int]:
    """One page of drafts (the most recently changed first) and the total number of drafts."""
    total = session.scalar(select(func.count()).select_from(Draft)) or 0
    rows = session.execute(
        select(Draft, Digest, TgTarget)
        .outerjoin(Digest, Digest.id == Draft.digest_id)
        .outerjoin(TgTarget, TgTarget.id == Draft.target_id)
        .order_by(Draft.updated_at.desc(), Draft.id.desc())
        .limit(PAGE_SIZE)
        .offset((page - 1) * PAGE_SIZE)
    ).all()
    return [
        {
            "draft": draft,
            "title": story_title(digest, draft.story_key),
            "digest_id": draft.digest_id,
            "target_label": target_label(target),
        }
        for draft, digest, target in rows
    ], total


@router.get("/drafts", response_class=HTMLResponse)
def drafts_index(
    request: Request, session: SessionDep, page: Annotated[int, Query(ge=1, le=10_000)] = 1
):
    page = max(page, 1)
    rows, total = draft_rows(session, page)
    context = {
        "rows": rows,
        "page": page,
        "has_prev": page > 1,
        "has_next": page * PAGE_SIZE < total,
        "status_labels": STATUS_LABELS,
    }
    return templates.TemplateResponse(request, "drafts.html", context)


@router.post("/digests/{digest_id}/stories/{story_key:path}/draft")
def draft_create(
    request: Request, digest_id: int, story_key: str, session: SessionDep, llm: LlmDep
):
    """Make a draft from the story of a digest (synchronously) and open it."""
    digest = session.get(Digest, digest_id)
    if digest is None:
        raise HTTPException(404, "Сводка не найдена")
    try:
        # The LLM call goes first: the gateway commits the session after writing llm_usage.
        draft = create_draft(session, digest, story_key, llm=llm)
    except StoryNotFound as e:
        return _fail(session, str(e))
    except BudgetExceeded:
        return _fail(session, "Месячный лимит расходов на LLM исчерпан.")
    except PeakHoursDeferred:
        return _fail(session, "Сейчас часы пик: вызов отложен, попробуйте позже.")
    except DraftFailed as e:
        return _fail(session, str(e))
    except LLMError as e:
        return _fail(session, f"Ошибка обращения к LLM: {e}")
    except LookupError:
        return _fail(session, "Нет активного промпта черновика.")
    session.commit()
    return _done(request, f"/drafts/{draft.id}")


@router.get("/drafts/{draft_id}", response_class=HTMLResponse)
def draft_page(request: Request, draft_id: int, session: SessionDep, notice: str = ""):
    draft = _get_draft(session, draft_id)
    digest = session.get(Digest, draft.digest_id)
    targets = publish_targets(session)
    default = default_publish_target(session)
    target = session.get(TgTarget, draft.target_id) if draft.target_id else None
    context = {
        "draft": draft,
        "title": story_title(digest, draft.story_key),
        "status_label": STATUS_LABELS.get(draft.status, draft.status),
        "targets": targets,
        "default_target_id": default.id if default else None,
        "can_publish": bool(targets),
        "target_label": target_label(target),
        "max_text": MAX_TEXT,
        "notice": NOTICES.get(notice),
        "length": len((draft.text or "").strip()),
        # post links of private channels (`post_url`) open only for members
        "private_links": PRIVATE_LINK in (draft.text or ""),
    }
    return templates.TemplateResponse(request, "draft.html", context)


@router.post("/drafts/{draft_id}/preview", response_class=HTMLResponse)
def draft_preview(
    request: Request, draft_id: int, session: SessionDep, text: Annotated[str, Form()] = ""
):
    """HTMX fragment: the text as plain escaped text (line breaks kept) and its length."""
    _get_draft(session, draft_id)
    length = len(text.strip())
    context = {"text": text, "length": length, "max_text": MAX_TEXT, "over": length > MAX_TEXT}
    return templates.TemplateResponse(request, "_draft_preview.html", context)


@router.post("/drafts/{draft_id}/save")
def draft_save(
    request: Request, draft_id: int, session: SessionDep, text: Annotated[str, Form()] = ""
):
    draft = _get_draft(session, draft_id)
    was_approved = draft.status == "approved"
    try:
        update_text(session, draft, text)
    except ValueError as e:  # includes DraftStateError
        return _fail(session, str(e))
    session.commit()
    notice = "reverted" if was_approved else "saved"
    return _done(request, f"/drafts/{draft_id}?notice={notice}")


@router.post("/drafts/{draft_id}/approve")
def draft_approve(request: Request, draft_id: int, session: SessionDep):
    draft = _get_draft(session, draft_id)
    try:
        approve(session, draft)
    except DraftStateError as e:
        return _fail(session, str(e))
    session.commit()
    return _done(request, f"/drafts/{draft_id}?notice=approved")


@router.post("/drafts/{draft_id}/publish")
def draft_publish(
    request: Request,
    draft_id: int,
    session: SessionDep,
    sender: SenderDep,
    target_id: Annotated[str, Form()] = "",
):
    """Send an approved draft to the chosen publishing channel. Only by this explicit POST.

    No `target_id` means the default channel; a missing target or one of another kind is a 400.
    """
    draft = _get_draft(session, draft_id)
    target_id = target_id.strip()
    if target_id:
        try:
            target = session.get(TgTarget, int(target_id))
        except ValueError:
            target = None
        if target is None or target.kind != "publish":
            return _fail(session, "Канал публикации не найден")
    else:
        target = default_publish_target(session)
    try:
        publish(session, draft, target, send=sender)
    except (DraftStateError, PublishError) as e:
        return _fail(session, str(e))
    session.commit()
    return _done(request, f"/drafts/{draft_id}?notice=published")


@router.post("/drafts/{draft_id}/mark-published")
def draft_mark_published(request: Request, draft_id: int, session: SessionDep):
    """The author saw the message in the channel: settle a stuck `publishing` as `published`."""
    return _resolve(request, session, draft_id, True)


@router.post("/drafts/{draft_id}/back-to-approved")
def draft_back_to_approved(request: Request, draft_id: int, session: SessionDep):
    """Nothing in the channel: return a stuck `publishing` to `approved` (nothing is sent)."""
    return _resolve(request, session, draft_id, False)


def _resolve(request: Request, session: Session, draft_id: int, published: bool) -> Response:
    draft = _get_draft(session, draft_id)
    try:
        resolve_publishing(session, draft, published)
    except DraftStateError as e:
        return _fail(session, str(e))
    session.commit()
    notice = "marked_published" if published else "returned"
    return _done(request, f"/drafts/{draft_id}?notice={notice}")
