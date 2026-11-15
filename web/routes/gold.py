"""Gold set section: reference extractions of posts, hand editing, and scored runs.

Items are added from the current extraction of a post ("В эталон" button in the post block)
and edited as JSON by hand. The library `core/extraction/gold.py` only flushes; routes commit.
"""

import json
from typing import Annotated, Any

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import Channel, GoldItem, GoldRun, Post, Prompt
from core.extraction.gold import add_from_extraction, delete_item, update_item
from web.deps import SessionDep
from web.routes.posts import _get_post, _render_block
from web.templating import templates

PAGE_SIZE = 50
RUNS_LIMIT = 50
NOTE_LIMIT = 2000

router = APIRouter()


def gold_rows(session: Session, page: int) -> tuple[list[dict[str, Any]], int]:
    """One page of gold items (newest first) with their posts and channels, and the total."""
    total = session.scalar(select(func.count()).select_from(GoldItem)) or 0
    rows = session.execute(
        select(GoldItem, Post, Channel)
        .join(Post, Post.id == GoldItem.post_id)
        .join(Channel, Channel.id == Post.channel_id)
        .order_by(GoldItem.created_at.desc(), GoldItem.id.desc())
        .limit(PAGE_SIZE)
        .offset((page - 1) * PAGE_SIZE)
    ).all()
    return [
        {
            "id": item.id,
            "post": post,
            "channel": channel.title
            or (f"@{channel.username}" if channel.username else None)
            or f"канал {channel.id}",
            "summary": (item.data or {}).get("summary") or "—",
            "skip": bool((item.data or {}).get("skip")),
            "has_note": bool(item.note),
            "updated_at": item.updated_at,
        }
        for item, post, channel in rows
    ], total


def run_rows(session: Session) -> list[dict[str, Any]]:
    """Latest scored runs: prompt, model, number of posts, key scores, cost."""
    rows = session.execute(
        select(GoldRun, Prompt.kind, Prompt.version)
        .join(Prompt, Prompt.id == GoldRun.prompt_id)
        .order_by(GoldRun.created_at.desc(), GoldRun.id.desc())
        .limit(RUNS_LIMIT)
    ).all()
    return [
        {
            "id": run.id,
            "prompt_id": run.prompt_id,
            "prompt": f"{kind} v{version}",
            "model": run.model,
            "items": run.items,
            "missing": (run.scores or {}).get("missing", 0),
            "scores": run.scores or {},
            "cost_usd": run.cost_usd,
            "created_at": run.created_at,
        }
        for run, kind, version in rows
    ]


@router.get("/gold", response_class=HTMLResponse)
def gold_index(
    request: Request, session: SessionDep, page: Annotated[int, Query(ge=1, le=10_000)] = 1
):
    rows, total = gold_rows(session, page)
    context = {
        "rows": rows,
        "total": total,
        "runs": run_rows(session),
        "runs_limit": RUNS_LIMIT,
        "page": page,
        "has_prev": page > 1,
        "has_next": page * PAGE_SIZE < total,
    }
    return templates.TemplateResponse(request, "gold.html", context)


def _get_item(session: Session, item_id: int) -> GoldItem:
    item = session.get(GoldItem, item_id)
    if item is None:
        raise HTTPException(404, "Эталон не найден")
    return item


def _render_item(
    request: Request,
    session: Session,
    item: GoldItem,
    *,
    status_code: int = 200,
    raw: str | None = None,
    note: str | None = None,
    error: str | None = None,
    message: str | None = None,
):
    post = session.get(Post, item.post_id)
    channel = session.get(Channel, post.channel_id) if post else None
    context = {
        "item": item,
        "post": post,
        "channel": channel,
        "raw": raw if raw is not None else json.dumps(item.data, ensure_ascii=False, indent=2),
        "note": note if note is not None else (item.note or ""),
        "note_limit": NOTE_LIMIT,
        "error": error,
        "message": message,
    }
    return templates.TemplateResponse(request, "gold_item.html", context, status_code=status_code)


@router.get("/gold/{item_id}", response_class=HTMLResponse)
def gold_item_page(
    request: Request, item_id: int, session: SessionDep, saved: Annotated[int, Query()] = 0
):
    item = _get_item(session, item_id)
    return _render_item(request, session, item, message="Сохранено." if saved else None)


@router.post("/gold/{item_id}", response_class=HTMLResponse)
def gold_item_save(
    request: Request,
    item_id: int,
    session: SessionDep,
    data: str = Form(""),
    note: str = Form(""),
):
    """Replace the reference extraction by the edited JSON; a bad JSON is a 400 with the input."""
    item = _get_item(session, item_id)
    if len(note) > NOTE_LIMIT:
        return _render_item(
            request,
            session,
            item,
            status_code=400,
            raw=data,
            note=note,
            error=f"Примечание длиннее {NOTE_LIMIT} символов.",
        )
    try:
        update_item(session, item_id, data, note)
    except ValueError as exc:
        session.rollback()
        item = _get_item(session, item_id)
        return _render_item(
            request, session, item, status_code=400, raw=data, note=note, error=str(exc)
        )
    session.commit()
    return RedirectResponse(f"/gold/{item_id}?saved=1", status_code=303)


@router.post("/gold/{item_id}/delete")
def gold_item_delete(item_id: int, session: SessionDep):
    """Remove the gold item (the post and its extractions stay)."""
    try:
        delete_item(session, item_id)
    except LookupError:
        raise HTTPException(404, "Эталон не найден") from None
    session.commit()
    return RedirectResponse("/gold", status_code=303)


@router.post("/posts/{post_id}/gold", response_class=HTMLResponse)
def post_to_gold(request: Request, post_id: int, session: SessionDep):
    """Copy the current extraction of a post into the gold set (HTMX part of the post block)."""
    post = _get_post(session, post_id)
    try:
        _item, created = add_from_extraction(session, post_id)
    except LookupError as exc:
        return _render_block(request, session, post, status_code=400, error=str(exc))
    if not created:
        return _render_block(request, session, post, message="Пост уже в эталоне.")
    session.commit()
    return _render_block(request, session, post, message="Пост добавлен в эталон.")
