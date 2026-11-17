"""Digest section: the latest digest (also the home page), past digests, "build now"."""

import logging
from datetime import UTC, datetime
from html import escape
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import Channel, Digest, Post
from core.db.settings import get_setting
from core.digest.build import DigestFailed, build_digest, digest_lock, estimate_input_posts
from core.digest.schedule import last_digest_error
from core.llm_gateway import BudgetExceeded, LLMError, PeakHoursDeferred
from core.llm_gateway.stats import estimate_cost
from web.deps import LlmDep, SessionDep
from web.routes.metrics import plural_posts
from web.templating import templates

log = logging.getLogger(__name__)

PAGE_SIZE = 50

router = APIRouter()


def _role(channel: Channel) -> str:
    return ", ".join(r for r in (channel.role_main, channel.role_extra) if r)


def _channel_name(channel: Channel | None, channel_id: Any) -> str:
    if channel is not None:
        name = channel.title or (f"@{channel.username}" if channel.username else None)
        if name:
            return name
    return f"канал {channel_id}"


def _int_id(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def story_views(session: Session, content: dict[str, Any]) -> list[dict[str, Any]]:
    """Stories of a digest ready for the template: channel names, roles and post links.

    Posts and channels of all stories (positions, `first_post_id`, `echo`) are loaded with two
    queries. A post without a url links to the channel page; a missing post or channel is shown
    as plain text. `first` and `echo` link only to `posts.url`; old digests have neither.
    """
    stories = [s for s in (content or {}).get("stories") or [] if isinstance(s, dict)]
    post_ids: set[int | None] = set()
    channel_ids: set[int | None] = set()
    for story in stories:
        for position in story.get("positions") or []:
            channel_ids.add(position.get("channel_id"))
            post_ids.update(position.get("post_ids") or [])
        post_ids.add(_int_id(story.get("first_post_id")))
        for item in story.get("echo") or []:
            if isinstance(item, dict):
                channel_ids.add(_int_id(item.get("channel_id")))
                post_ids.add(_int_id(item.get("post_id")))
    post_ids.discard(None)
    posts = {}
    if post_ids:
        posts = {p.id: p for p in session.scalars(select(Post).where(Post.id.in_(post_ids)))}
    channel_ids.update(p.channel_id for p in posts.values())
    channel_ids.discard(None)
    channels = {}
    if channel_ids:
        channels = {
            c.id: c for c in session.scalars(select(Channel).where(Channel.id.in_(channel_ids)))
        }

    views = []
    for story in stories:
        positions = []
        for position in story.get("positions") or []:
            channel_id = position.get("channel_id")
            channel = channels.get(channel_id)
            links = []
            for post_id in position.get("post_ids") or []:
                post = posts.get(post_id)
                if post is None:
                    links.append({"label": f"пост {post_id}", "url": None, "external": False})
                    continue
                label = f"пост {post.tg_msg_id}"
                if post.url:
                    links.append({"label": label, "url": post.url, "external": True})
                else:
                    links.append(
                        {"label": label, "url": f"/channels/{post.channel_id}", "external": False}
                    )
            positions.append(
                {
                    "channel_id": channel_id,
                    "channel_name": _channel_name(channel, channel_id),
                    "role": _role(channel) if channel else "",
                    "text": position.get("text") or "",
                    "links": links,
                }
            )
        first = None
        first_post = posts.get(_int_id(story.get("first_post_id")))
        if first_post is not None:
            first = {
                "channel_name": _channel_name(
                    channels.get(first_post.channel_id), first_post.channel_id
                ),
                "url": first_post.url or None,
            }
        echo = []
        for item in story.get("echo") or []:
            if not isinstance(item, dict):
                continue
            echo_channel_id = _int_id(item.get("channel_id"))
            echo_post = posts.get(_int_id(item.get("post_id")))
            echo.append(
                {
                    "channel_name": _channel_name(channels.get(echo_channel_id), echo_channel_id),
                    "url": (echo_post.url or None) if echo_post else None,
                }
            )
        views.append(
            {
                "key": story.get("key"),
                "title": story.get("title") or story.get("key") or "Без названия",
                "what_happened": story.get("what_happened"),
                "positions": positions,
                "disagreement": story.get("disagreement"),
                "new_vs_previous": story.get("new_vs_previous"),
                "continues": story.get("continues"),
                "cross_side": story.get("cross_side") or None,
                "story_id": _int_id(story.get("story_id")),
                "first": first,
                "echo": echo,
            }
        )
    return views


def digest_rows(session: Session, page: int) -> tuple[list[dict[str, Any]], int]:
    """One page of the digest list (newest first) and the total number of digests."""
    total = session.scalar(select(func.count()).select_from(Digest)) or 0
    stories_count = func.coalesce(func.jsonb_array_length(Digest.content["stories"]), 0)
    rows = session.execute(
        select(Digest.id, Digest.created_at, Digest.cost_usd, stories_count)
        .order_by(Digest.created_at.desc(), Digest.id.desc())
        .limit(PAGE_SIZE)
        .offset((page - 1) * PAGE_SIZE)
    ).all()
    return [
        {"id": i, "created_at": created, "cost_usd": cost, "stories": n}
        for i, created, cost, n in rows
    ], total


def _left_posts(digest: Digest | None) -> int:
    """Posts that did not fit into the digest and wait for the next one (0 for old digests)."""
    value = ((digest.content if digest else None) or {}).get("left_posts")
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _render_page(
    request: Request, session: Session, digest: Digest | None, page: int = 1
) -> HTMLResponse:
    now = datetime.now(UTC)
    n_posts = estimate_input_posts(session, now)
    rows, total = digest_rows(session, page)
    context = {
        "digest": digest,
        "left_posts": _left_posts(digest),
        "stories": story_views(session, digest.content) if digest else [],
        "rows": rows,
        "page": page,
        "has_prev": page > 1,
        "has_next": page * PAGE_SIZE < total,
        "n_posts_text": plural_posts(n_posts),
        "estimate": estimate_cost(session, "digest", n_posts),
        "draft_estimate": estimate_cost(session, "draft", 1),
        "digest_times": get_setting(session, "digest_times", []),
        "last_error": last_digest_error(session, now),
    }
    return templates.TemplateResponse(request, "digest.html", context)


def _latest(session: Session) -> Digest | None:
    return session.scalar(select(Digest).order_by(Digest.created_at.desc(), Digest.id.desc()))


@router.get("/", response_class=HTMLResponse)
@router.get("/digests", response_class=HTMLResponse)
def digests_index(
    request: Request, session: SessionDep, page: Annotated[int, Query(ge=1, le=10_000)] = 1
):
    return _render_page(request, session, _latest(session), max(page, 1))


@router.post("/digests/build")
def digests_build(request: Request, session: SessionDep, llm: LlmDep):
    """Build a digest now (synchronously). No bot notification: that is for the schedule."""

    def fail(text: str):
        session.rollback()
        return HTMLResponse(f'<p class="status fail">{escape(text)}</p>', status_code=400)

    # The lock covers the build and the commit (the worker may be building a digest right now).
    with digest_lock(session) as got:
        if not got:
            return fail("Сводка уже собирается — обновите страницу через минуту")
        try:
            # The LLM call goes first: the gateway commits the session after writing llm_usage.
            digest = build_digest(session, datetime.now(UTC), llm=llm)
        except BudgetExceeded:
            return fail("Месячный лимит расходов на LLM исчерпан.")
        except PeakHoursDeferred:
            return fail("Сейчас часы пик: вызов отложен, попробуйте позже.")
        except DigestFailed as e:
            return fail(str(e))
        except LLMError as e:
            return fail(f"Ошибка обращения к LLM: {e}")
        except LookupError:
            return fail("Нет активного промпта сводки.")
        if digest is None:
            return fail("Нет новых постов для сводки")
        session.commit()
    url = f"/digests/{digest.id}"
    if request.headers.get("HX-Request"):
        return Response(status_code=200, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


@router.get("/digests/{digest_id}", response_class=HTMLResponse)
def digest_page(
    request: Request,
    digest_id: int,
    session: SessionDep,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
):
    digest = session.get(Digest, digest_id)
    if digest is None:
        raise HTTPException(404, "Сводка не найдена")
    return _render_page(request, session, digest, max(page, 1))
