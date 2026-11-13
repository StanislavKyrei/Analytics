"""Channel post drafts made from one digest story (P2.md, "Черновики").

`create_draft` collects the story, the positions, the confirmed quotes of the story posts and
their links, asks the model for the text of a Telegram post and stores a `Draft` with status
`draft`. Then the text can be edited (`update_text`), approved (`approve`) and published to the
author's channel (`publish`); statuses go draft -> approved -> publishing -> published
(`publishing` is committed before the send; a stuck one is settled by `resolve_publishing`).
Nothing is published automatically: only an explicit `publish` call sends the message. The
caller commits (except the one commit of `publish` before the send).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.bot import BotError, send_message
from core.db.models import Channel, Digest, Draft, Extraction, Post, Prompt, TgTarget
from core.llm_gateway import LLMBadResponse, LLMResult, call_llm
from core.prompts import active_prompt
from core.telegram_setup import send_via_target

logger = logging.getLogger(__name__)

# The Bot API limit is 4096 characters; the prompt asks for 4000 to keep a margin.
MAX_TEXT = 4000
# At most this many posts of the story go into the input (in the order of the positions).
MAX_POSTS = 20
QUOTE_CLIP = 500
# One call and one retry after an unusable answer.
MAX_ATTEMPTS = 2
# A link is `http(s)://...` or `t.me/...` without a scheme; trailing punctuation is not part of it.
_URL_RE = re.compile(r"(?:https?://|(?<![\w/.@-])t\.me/)[^\s<>]+", re.IGNORECASE)
_URL_TAIL = ".,;:!?)»\"'"


class StoryNotFound(LookupError):
    """The digest has no story with the key (message in Russian)."""


class DraftFailed(Exception):
    """The model gave no usable text after the retry (message in Russian)."""


class DraftStateError(ValueError):
    """The action is not allowed in the current status of the draft (message in Russian)."""


class PublishError(Exception):
    """The draft could not be sent: no publishing channel or the Bot API failed (Russian text).

    The status of the draft is back to `approved`. The message never contains the bot token.
    """


def find_story(digest: Digest, story_key: str) -> dict[str, Any]:
    """The story of the digest by key; `StoryNotFound` when there is none."""
    for story in (digest.content or {}).get("stories") or []:
        if isinstance(story, dict) and story.get("key") == story_key:
            return story
    raise StoryNotFound(f"В сводке {digest.id} нет сюжета с ключом «{story_key}»")


def _role(channel: Channel | None) -> str | None:
    roles = [r for r in (channel.role_main, channel.role_extra) if r] if channel else []
    return ", ".join(roles) if roles else None


def _title(channel: Channel | None) -> str | None:
    return (channel.title or channel.username) if channel else None


def _quotes(data: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Claims whose quote was found in the post text (the others are never used)."""
    result = []
    for claim in (data or {}).get("claims") or []:
        if not isinstance(claim, dict) or claim.get("quote_ok") is not True:
            continue
        quote = (claim.get("quote") or "").strip()
        if quote:
            result.append(
                {"claim": claim.get("text"), "kind": claim.get("kind"), "quote": quote[:QUOTE_CLIP]}
            )
    return result


def collect_draft_input(session: Session, digest: Digest, story: dict[str, Any]) -> dict[str, Any]:
    """Input of the draft prompt: story, positions, posts with confirmed quotes and links.

    Post ids are taken from the positions (deduplicated, in order) up to `MAX_POSTS`; ids that
    no longer exist are skipped. Positions keep only the posts that went into `posts`.
    """
    positions = [p for p in story.get("positions") or [] if isinstance(p, dict)]
    post_ids: list[int] = []
    for position in positions:
        for post_id in position.get("post_ids") or []:
            if isinstance(post_id, int) and post_id not in post_ids:
                post_ids.append(post_id)
    post_ids = post_ids[:MAX_POSTS]

    rows = session.execute(
        select(Post, Extraction.data)
        .outerjoin(Extraction, (Extraction.post_id == Post.id) & Extraction.is_current)
        .where(Post.id.in_(post_ids))
    ).all()
    by_id = {post.id: (post, data) for post, data in rows}
    channel_ids = {p.get("channel_id") for p in positions} | {post.channel_id for post, _ in rows}
    channels = {
        c.id: c
        for c in session.scalars(select(Channel).where(Channel.id.in_(channel_ids - {None})))
    }

    posts = []
    for post_id in post_ids:
        if post_id not in by_id:
            continue
        post, data = by_id[post_id]
        posts.append(
            {
                "id": post.id,
                "channel": _title(channels.get(post.channel_id)),
                "date": post.date.isoformat(),
                "url": post.url,
                "summary": (data or {}).get("summary"),
                "quotes": _quotes(data),
            }
        )
    used = {p["id"] for p in posts}

    return {
        "story": {
            "key": story.get("key"),
            "title": story.get("title"),
            "what_happened": story.get("what_happened"),
            "disagreement": story.get("disagreement"),
            "new_vs_previous": story.get("new_vs_previous"),
        },
        "positions": [
            {
                "channel": _title(channels.get(p.get("channel_id"))),
                "role": _role(channels.get(p.get("channel_id"))),
                "text": p.get("text"),
                "post_ids": [i for i in dict.fromkeys(p.get("post_ids") or []) if i in used],
            }
            for p in positions
        ],
        "posts": posts,
    }


def _normalize_url(url: str) -> str:
    """Link form for comparison: trailing punctuation cut, `t.me/...` as `https://t.me/...`."""
    url = url.rstrip(_URL_TAIL)
    if url.lower().startswith("t.me/"):
        url = "https://" + url
    return url


def parse_text(data: Any, allowed_urls: set[str]) -> str:
    """Text of the answer `{"text": "..."}`; `ValueError` (Russian message) when unusable.

    Every link in the text (`http(s)://...` or `t.me/...` without a scheme) must be one of
    `allowed_urls` (the `posts[].url` of the input); otherwise the model made it up.
    """
    if not isinstance(data, dict) or not isinstance(data.get("text"), str):
        raise ValueError('Ответ модели не соответствует формату {"text": "..."}')
    text = data["text"].strip()
    if not text:
        raise ValueError("Модель вернула пустой текст")
    if len(text) > MAX_TEXT:
        raise ValueError(f"Текст длиннее {MAX_TEXT} символов ({len(text)})")
    allowed = {_normalize_url(u) for u in allowed_urls}
    for match in _URL_RE.finditer(text):
        url = _normalize_url(match.group())
        if url not in allowed:
            raise ValueError(f"В тексте ссылка не из постов сюжета: {url}")
    return text


def generate_draft_text(
    session: Session,
    digest: Digest,
    story_key: str,
    prompt: Prompt | None = None,
    purpose: str = "draft",
    llm: Callable[..., LLMResult] = call_llm,
) -> str:
    """Ask the model for the text of a draft for the story; nothing is saved.

    `prompt` is a version of the draft prompt (the active one when None); `purpose` goes to the
    gateway (`draft_trial` for trial runs). An unknown `story_key` raises `StoryNotFound`
    before any call. An unusable answer (bad JSON, no text, empty text or longer than
    `MAX_TEXT`; a long text is rejected, not cut, so that links are not lost; a link that is not
    the `url` of a post of the input) is retried once,
    then `DraftFailed`. Gateway errors (`BudgetExceeded`, `PeakHoursDeferred`, other
    `LLMError`) propagate without retry.
    """
    story = find_story(digest, story_key)
    if prompt is None:
        prompt = active_prompt(session, "draft")
    draft_input = collect_draft_input(session, digest, story)
    allowed_urls = {p["url"] for p in draft_input["posts"] if p.get("url")}
    user = json.dumps(draft_input, ensure_ascii=False)

    text: str | None = None
    last_error: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            result = llm(
                session,
                purpose=purpose,
                priority="daily",
                system=prompt.text,
                user=user,
                items=1,
            )
        except LLMBadResponse as exc:
            last_error = exc
            logger.warning("draft: unusable answer (attempt %d): %s", attempt, exc)
            continue
        try:
            text = parse_text(result.data, allowed_urls)
            break
        except ValueError as exc:
            last_error = exc
            logger.warning("draft: bad answer (attempt %d): %s", attempt, exc)
    if text is None:
        raise DraftFailed(f"Не удалось получить черновик от модели: {last_error}") from last_error
    return text


def create_draft(
    session: Session,
    digest: Digest,
    story_key: str,
    llm: Callable[..., LLMResult] = call_llm,
) -> Draft:
    """Make and add (flush) a draft for the story; the caller commits.

    The text comes from `generate_draft_text` (errors: see there). The LLM call is made before
    any change in the database (the gateway commits `llm_usage` itself).
    """
    text = generate_draft_text(session, digest, story_key, llm=llm)
    draft = Draft(digest_id=digest.id, story_key=story_key, text=text, status="draft")
    session.add(draft)
    session.flush()
    return draft


def _clean_text(text: str) -> str:
    """Stripped text; `ValueError` (Russian message) when empty or longer than `MAX_TEXT`."""
    text = (text or "").strip()
    if not text:
        raise ValueError("Текст черновика не может быть пустым")
    if len(text) > MAX_TEXT:
        raise ValueError(f"Текст длиннее {MAX_TEXT} символов ({len(text)})")
    return text


def update_text(session: Session, draft: Draft, text: str) -> Draft:
    """Replace the text of a `draft` or `approved` draft; the caller commits.

    Editing an approved draft returns it to `draft` (it has to be approved again). A published
    or `publishing` draft cannot be edited (`DraftStateError`); an empty or too long text
    raises `ValueError`.
    """
    if draft.status == "publishing":
        raise DraftStateError("Черновик публикуется: текст нельзя изменить, проверьте канал")
    if draft.status not in ("draft", "approved"):
        raise DraftStateError("Опубликованный черновик нельзя изменить")
    draft.text = _clean_text(text)
    draft.status = "draft"
    session.flush()
    return draft


def approve(session: Session, draft: Draft) -> Draft:
    """Approve a `draft` (draft -> approved); the caller commits."""
    if draft.status == "approved":
        raise DraftStateError("Черновик уже одобрен")
    if draft.status != "draft":
        raise DraftStateError("Одобрить можно только черновик в статусе «черновик»")
    if not (draft.text or "").strip():
        raise DraftStateError("Пустой черновик нельзя одобрить")
    draft.status = "approved"
    session.flush()
    return draft


def publish(
    session: Session,
    draft: Draft,
    target: TgTarget | None,
    send: Callable[..., int] = send_message,
) -> Draft:
    """Send an approved draft to the publishing `target` and mark it `published`.

    The message goes through the bot of the target (`send_via_target`). Allowed only for status
    `approved`: a draft that is not approved raises `DraftStateError`, and so does an already
    published one (no second send) and one in `publishing` (a publication is running or was
    interrupted: the author has to check the channel, see `resolve_publishing`). The row is
    locked and refreshed before the check, so a double click cannot send the draft twice.
    No target raises `PublishError` before sending.

    After the checks the status `publishing` is written and COMMITTED before the send (the only
    commit inside this module): if the process dies or the final commit fails after the
    message went out, the database still says `publishing` and a second send is impossible.
    A `BotError` from the send (including an unreadable bot token) returns the status to
    `approved` (committed) and is re-raised as `PublishError` with the same text. On success
    `published_msg_id`, `target_id` and the status `published` are saved (flush); the caller
    commits.
    """
    locked = _lock(session, draft)
    if locked.status == "published":
        raise DraftStateError("Черновик уже опубликован")
    if locked.status == "publishing":
        raise DraftStateError("Публикация уже идёт или прервалась — проверьте канал")
    if locked.status != "approved":
        raise DraftStateError("Черновик не одобрен: сначала одобрите его")

    if target is None:
        raise PublishError("Не задан канал публикации — добавьте его в разделе «Разработчик»")

    draft_id, text, target_id = locked.id, locked.text, target.id
    locked.status = "publishing"
    session.commit()

    try:
        message_id = send_via_target(session, target, text, send=send)
    except BotError as exc:
        # The send failed for sure (nothing went out): the draft can be published again.
        locked = _lock(session, draft)
        locked.status = "approved"
        session.commit()
        raise PublishError(f"Не удалось опубликовать: {exc}") from exc

    locked = _lock(session, draft)
    locked.published_msg_id = message_id
    locked.target_id = target_id
    locked.status = "published"
    session.flush()
    logger.info("draft %s published to target %s", draft_id, target_id)
    return locked


def _lock(session: Session, draft: Draft) -> Draft:
    """The draft row locked (`FOR UPDATE`) and refreshed from the database."""
    return session.execute(
        select(Draft)
        .where(Draft.id == draft.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()


def resolve_publishing(session: Session, draft: Draft, published: bool) -> Draft:
    """Settle a draft stuck in `publishing` by the author's decision; the caller commits.

    `published=True` (the author saw the message in the channel) -> `published`, the message id
    stays empty (it is unknown); `False` (nothing in the channel) -> back to `approved`. Any
    other status raises `DraftStateError`. Nothing is sent.
    """
    locked = _lock(session, draft)
    if locked.status != "publishing":
        raise DraftStateError("Черновик не в статусе «публикуется»")
    locked.status = "published" if published else "approved"
    session.flush()
    return locked
