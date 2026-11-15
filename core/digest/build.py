"""Building a digest: one LLM call over the posts waiting for a digest (P2.md, "Сводка").

`build_digest` collects the input, asks the model for stories, drops everything that is not
backed by the input (foreign post ids, foreign channels, empty positions and stories), sorts
the stories, stores a `Digest` and marks all selected posts with `posts.digest_id`, so that
the next digest does not take them again. The caller commits.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select, text, update
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from core.db.models import Digest, Post, Prompt
from core.digest.input import collect_input, period_for
from core.llm_gateway import LLMBadResponse, LLMResult, call_llm
from core.prompts import active_prompt

logger = logging.getLogger(__name__)

# One call and one retry after an unusable answer.
MAX_ATTEMPTS = 2

# A story key goes into a URL path and a draft link: lowercase latin, digits, hyphens.
STORY_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

# Advisory lock key (PostgreSQL, session-level): one digest build at a time, worker or web.
DIGEST_LOCK_KEY = 7_303_001


@contextmanager
def digest_lock(session: Session) -> Iterator[bool]:
    """Hold the digest-build lock for the block; yields False when someone else holds it.

    A session-level `pg_try_advisory_lock` lives on one connection, so it is taken and released
    on a connection of its own: for an Engine bind a separate `connect()` for the whole block
    (the session's pooled connection is committed and returned in the middle of a build); for a
    Connection bind (tests) that connection itself. The lock must cover `build_digest` and the
    caller's `session.commit()`, otherwise the next builder would still see the posts without
    `digest_id`. The lock is released and the own connection closed even on an exception.
    """
    bind = session.get_bind()
    own = None if isinstance(bind, Connection) else bind.connect()
    connection = bind if own is None else own
    got = False
    try:
        got = bool(
            connection.execute(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": DIGEST_LOCK_KEY}
            ).scalar()
        )
        yield got
    finally:
        try:
            if got:
                connection.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": DIGEST_LOCK_KEY}
                )
        except Exception:
            # A dead connection loses its session-level lock; do not let the pool reuse it.
            if own is not None:
                own.invalidate()
            logger.warning("digest lock: unlock failed", exc_info=True)
        finally:
            if own is not None:
                own.close()


class DigestSchemaError(ValueError):
    """The model answer does not match the digest schema (message in Russian)."""


class DigestFailed(Exception):
    """The model gave no usable answer after the retry."""


class Position(BaseModel):
    model_config = ConfigDict(extra="ignore")

    channel_id: int
    post_ids: list[int] = Field(default_factory=list)
    text: str = ""


class Story(BaseModel):
    model_config = ConfigDict(extra="ignore")

    key: str = Field(min_length=1)
    title: str = Field(min_length=1)
    what_happened: str | None = None
    positions: list[Position]
    disagreement: str | None = None
    new_vs_previous: str | None = None
    continues: str | None = None


class DigestResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    stories: list[Story]


def parse_digest(data: Any) -> DigestResponse:
    """Validate a model answer; `DigestSchemaError` with a Russian message when it is wrong."""
    if not isinstance(data, dict):
        raise DigestSchemaError("Ответ модели не является JSON-объектом")
    try:
        return DigestResponse.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        raise DigestSchemaError(
            f"Ответ модели не соответствует схеме сводки: {where}: {first['msg']}"
        ) from exc


def estimate_input_posts(session: Session, now: datetime) -> int:
    """Number of posts a digest built at `now` would get (no LLM call)."""
    return len(collect_input(session, now)[0]["posts"])


def _free_key(base: str, taken: set[str]) -> str:
    """`base`, else `base-2`, `base-3`, ... (cut to fit STORY_KEY_RE): the first one not taken."""
    n = 1
    while True:
        suffix = "" if n == 1 else f"-{n}"
        candidate = base[: 63 - len(suffix)] + suffix
        if candidate not in taken and STORY_KEY_RE.fullmatch(candidate):
            return candidate
        n += 1


def _unique_keys(keys: list[tuple[int, str]]) -> list[str]:
    """Safe unique keys for stories given as (1-based number in the answer, model key).

    A valid key stays; a repeated one becomes `<key>-2`, `<key>-3`; an invalid one becomes
    `story-<N>`. A replacement never takes a key that another story keeps.
    """
    taken = {key for _, key in keys if STORY_KEY_RE.fullmatch(key)}
    seen: set[str] = set()
    result: list[str] = []
    for number, key in keys:
        valid = STORY_KEY_RE.fullmatch(key) is not None
        if valid and key not in seen:
            seen.add(key)
            result.append(key)
            continue
        new_key = _free_key(key if valid else f"story-{number}", taken)
        taken.add(new_key)
        result.append(new_key)
        logger.warning("digest: story key %r replaced with %r", key, new_key)
    return result


def clean_stories(response: DigestResponse, digest_input: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep only what the input backs, fix the story keys, then sort the stories.

    A position keeps the post ids that are in the input and belong to the position's channel
    (foreign ones are removed); a position without such posts or with a channel that is not in
    the input is removed; a story without positions is removed. A story key that does not match
    `STORY_KEY_RE` becomes `story-<N>`, a repeated key gets `-2`, `-3` (`continues` is not
    touched). Order: more distinct channels first, then the newest post of the story (dates
    from the input), then the key.
    """
    post_dates = {p["id"]: datetime.fromisoformat(p["date"]) for p in digest_input["posts"]}
    post_channels = {p["id"]: int(p["channel_id"]) for p in digest_input["posts"]}
    channel_ids = {int(c) for c in digest_input["channels"]}

    kept_stories: list[tuple[int, Story]] = []
    for number, story in enumerate(response.stories, start=1):
        positions = []
        for position in story.positions:
            if position.channel_id not in channel_ids:
                logger.warning(
                    "digest: story %s: channel %s is not in the input, position dropped",
                    story.key,
                    position.channel_id,
                )
                continue
            post_ids = [
                pid
                for pid in dict.fromkeys(position.post_ids)
                if post_channels.get(pid) == position.channel_id
            ]
            if len(post_ids) != len(set(position.post_ids)):
                logger.warning("digest: story %s: foreign post ids dropped", story.key)
            if not post_ids:
                continue
            positions.append(position.model_copy(update={"post_ids": post_ids}))
        if not positions:
            logger.warning("digest: story %s has no usable positions, dropped", story.key)
            continue
        kept_stories.append((number, story.model_copy(update={"positions": positions})))

    keys = _unique_keys([(number, story.key) for number, story in kept_stories])
    cleaned: list[tuple[tuple[int, float, str], dict[str, Any]]] = []
    for (_, story), key in zip(kept_stories, keys, strict=True):
        kept = story.model_copy(update={"key": key})
        channels = {p.channel_id for p in kept.positions}
        newest = max(post_dates[pid] for p in kept.positions for pid in p.post_ids)
        cleaned.append(((-len(channels), -newest.timestamp(), key), kept.model_dump(mode="json")))
    cleaned.sort(key=lambda item: item[0])
    return [story for _, story in cleaned]


def add_sources(session: Session, stories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return new story dicts with `first_post_id` and `echo` added (the input is not mutated).

    `first_post_id`: the earliest post of the story by (`posts.date`, id), None without posts.
    `echo`: `[{"channel_id", "post_id"}]` — reposts (`origin_post_id` in the posts of the story)
    in channels other than the channel of their original, one per channel (the earliest), sorted
    by (date, id). Computed from the database: a repost collected later is not there. Two
    batched reads for all stories, no writes; the order of the stories is kept.
    """
    story_posts = [
        [pid for position in story.get("positions") or [] for pid in position["post_ids"]]
        for story in stories
    ]
    all_ids = {pid for ids in story_posts for pid in ids}
    if not all_ids:
        return [{**story, "first_post_id": None, "echo": []} for story in stories]

    originals = {
        pid: (date, channel_id)
        for pid, date, channel_id in session.execute(
            select(Post.id, Post.date, Post.channel_id).where(Post.id.in_(all_ids))
        )
    }
    reposts_by_origin: dict[int, list[tuple[datetime, int, int]]] = {}
    for rid, date, channel_id, origin_id in session.execute(
        select(Post.id, Post.date, Post.channel_id, Post.origin_post_id).where(
            Post.origin_post_id.in_(all_ids)
        )
    ):
        reposts_by_origin.setdefault(origin_id, []).append((date, rid, channel_id))

    result: list[dict[str, Any]] = []
    for story, ids in zip(stories, story_posts, strict=True):
        known = [pid for pid in dict.fromkeys(ids) if pid in originals]
        first = min(known, key=lambda pid: (originals[pid][0], pid)) if known else None
        earliest: dict[int, tuple[datetime, int]] = {}
        for pid in known:
            origin_channel = originals[pid][1]
            for date, rid, channel_id in reposts_by_origin.get(pid, []):
                if channel_id == origin_channel:
                    continue
                if channel_id not in earliest or (date, rid) < earliest[channel_id]:
                    earliest[channel_id] = (date, rid)
        echo = [
            {"channel_id": channel_id, "post_id": rid}
            for channel_id, (_, rid) in sorted(earliest.items(), key=lambda item: item[1])
        ]
        result.append({**story, "first_post_id": first, "echo": echo})
    return result


def _ask_model(
    session: Session,
    prompt: Prompt,
    digest_input: dict[str, Any],
    llm: Callable[..., LLMResult],
    purpose: str,
) -> tuple[DigestResponse, float, str | None]:
    """Call the model with the digest input; one retry after an unusable answer.

    Returns (parsed response, summed cost, model). `DigestFailed` after the retry; gateway
    errors other than `LLMBadResponse` propagate. Shared by `build_digest` and `trial_digest`.
    """
    user = json.dumps(digest_input, ensure_ascii=False)
    total_cost = 0.0
    model = None
    response: DigestResponse | None = None
    last_error: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            result = llm(
                session,
                purpose=purpose,
                priority="daily",
                system=prompt.text,
                user=user,
                items=len(digest_input["posts"]),
            )
        except LLMBadResponse as exc:
            last_error = exc
            logger.warning("digest: unusable answer (attempt %d): %s", attempt, exc)
            continue
        total_cost += result.cost_usd
        model = result.model
        try:
            response = parse_digest(result.data)
            break
        except DigestSchemaError as exc:
            last_error = exc
            logger.warning("digest: schema error (attempt %d): %s", attempt, exc)
    if response is None:
        raise DigestFailed(f"Не удалось получить сводку от модели: {last_error}") from last_error
    return response, total_cost, model


def trial_digest(
    session: Session,
    prompt: Prompt,
    llm: Callable[..., LLMResult] = call_llm,
) -> dict[str, Any]:
    """Trial run of a digest prompt over the input of the latest digest; nothing is saved.

    Returns {"old": stories of the latest digest, "new": cleaned stories of the new answer,
    "cost_usd", "input_posts"}. `LookupError` ("Сводок ещё нет") when there is no digest.
    Only the gateway writes (`llm_usage`, purpose `digest_trial`).
    """
    last = session.scalars(
        select(Digest).order_by(Digest.created_at.desc(), Digest.id.desc()).limit(1)
    ).first()
    if last is None:
        raise LookupError("Сводок ещё нет")
    digest_input, _, _ = collect_input(session, last.created_at, digest=last)
    response, cost, _model = _ask_model(session, prompt, digest_input, llm, "digest_trial")
    return {
        "old": (last.content or {}).get("stories") or [],
        "new": add_sources(session, clean_stories(response, digest_input)),
        "cost_usd": cost,
        "input_posts": len(digest_input["posts"]),
    }


def build_digest(
    session: Session,
    now: datetime,
    llm: Callable[..., LLMResult] = call_llm,
) -> Digest | None:
    """Build and add (flush) a digest from the posts waiting for one.

    Returns None, without an LLM call and without a record, when no post is waiting.
    An unusable answer (bad JSON or schema) is retried once; then `DigestFailed`. Gateway
    errors (`BudgetExceeded`, `PeakHoursDeferred`, other `LLMError`) propagate without retry.
    A digest whose stories are all dropped by the cleaning is still saved (with empty stories),
    otherwise the same posts would be sent to the model again on every tick.
    After saving, only the posts sent to the model get `digest_id`; those cut off by `MAX_POSTS`
    stay unmarked and wait for the next digest (their number is `content["left_posts"]`).
    `period_from`/`period_to` are for display only.
    """
    period_from, period_to = period_for(session, now)
    digest_input, post_ids, left_posts = collect_input(session, now)
    if not digest_input["posts"]:
        return None

    prompt = active_prompt(session, "digest")
    response, total_cost, model = _ask_model(session, prompt, digest_input, llm, "digest")

    digest = Digest(
        created_at=now,
        period_from=period_from,
        period_to=period_to,
        content={
            "stories": add_sources(session, clean_stories(response, digest_input)),
            "model": model,
            "input_posts": len(digest_input["posts"]),
            "left_posts": left_posts,
        },
        cost_usd=total_cost,
    )
    session.add(digest)
    session.flush()
    session.execute(update(Post).where(Post.id.in_(post_ids)).values(digest_id=digest.id))
    return digest
