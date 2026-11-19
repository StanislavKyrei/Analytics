"""Stories section: active persistent stories and the page of one story (read only)."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from core.digest.stories import (
    FEED_PAGE_SIZE,
    STORIES_PAGE_SIZE,
    story_detail,
    story_list,
    thesis_matrix,
)
from web.deps import SessionDep
from web.templating import templates

router = APIRouter()


@router.get("/stories", response_class=HTMLResponse)
def stories_index(
    request: Request, session: SessionDep, page: Annotated[int, Query(ge=1, le=10_000)] = 1
):
    rows, total = story_list(session, datetime.now(UTC), page)
    context = {
        "rows": rows,
        "total": total,
        "page": page,
        "has_prev": page > 1,
        "has_next": page * STORIES_PAGE_SIZE < total,
    }
    return templates.TemplateResponse(request, "stories.html", context)


@router.get("/stories/{story_id}", response_class=HTMLResponse)
def story_page(
    request: Request,
    story_id: int,
    session: SessionDep,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
):
    detail = story_detail(session, story_id, page)
    if detail is None:
        raise HTTPException(404, "Сюжет не найден")
    context = {
        **detail,
        "matrix": thesis_matrix(session, story_id),
        "page": page,
        "has_prev": page > 1,
        "has_next": page * FEED_PAGE_SIZE < detail["total"],
    }
    return templates.TemplateResponse(request, "story.html", context)
