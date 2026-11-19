"""Theses step (P11, "Тезисы"): theses over the stories of the freshest digest.

One LLM call per digest (up to `THESES_MAX_STORIES` stories). The model groups the claims of a
story into theses and says which claims support or oppose each one. The answer is data: every
id (`story_id`, `thesis_id`, `ref`) is checked against the input, a bad element is dropped, not
the whole answer. Library functions only `flush`; the step commits. The LLM is called before
any change in the base.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from core.db.models import (
    CHANNEL_IDLE_STATUSES,
    Channel,
    Digest,
    Extraction,
    Post,
    Story,
    Thesis,
    ThesisClaim,
)
from core.db.settings import get_setting
from core.llm_gateway import LLMBadResponse, LLMRejected, LLMResult, call_llm
from core.prompts import active_prompt

logger = logging.getLogger(__name__)

THESES_ENABLED_KEY = "theses_enabled"
# Only a digest created this recently is taken.
THESES_MAX_AGE = timedelta(hours=48)
THESES_MAX_STORIES = 10
THESES_MAX_CLAIMS = 40
# The latest theses of a story that go to the model as already existing.
THESES_HISTORY = 10
THESES_PER_STORY_MAX = 5
# A thesis needs claims of at least this many different channels.
THESES_MIN_CHANNELS = 2
# Calls per step run (one retry of an unusable answer) and runs per digest.
MAX_ATTEMPTS = 2
MAX_RUNS = 2
ERROR_MAX = 500


class ThesesSchemaError(ValueError):
    """The model answer is not the `{"stories": [...]}` object (message in Russian)."""


class ClaimRef(NamedTuple):
    post_id: int
    claim_id: str
    channel_id: int


class ParsedThesis(NamedTuple):
    thesis_id: int | None
    text: str
    support: list[ClaimRef]
    oppose: list[ClaimRef]


class ParsedStory(NamedTuple):
    story_id: int
    theses: list[ParsedThesis]


def _norm(text: str) -> str:
    return " ".join(text.split()).casefold()


def _latest_digest(session: Session, now: datetime) -> Digest | None:
    """The newest digest created within `THESES_MAX_AGE`; None when there is none."""
    return session.scalars(
        select(Digest)
        .where(Digest.created_at >= now - THESES_MAX_AGE)
        .order_by(Digest.created_at.desc(), Digest.id.desc())
        .limit(1)
    ).first()


def build_theses_input(session: Session, digest: Digest) -> dict[str, Any]:
    """Model input `{"stories": [...]}` for the stories of `digest`; `stories` may be empty.

    A story goes in when it has a `story_id` of an existing row (old digests have none), the
    positions hold at least two different channels and the claims found for it (`quote_ok is
    True`, current extractions of the posts of its positions) come from at least two channels
    (fewer cannot make a thesis). Up to `THESES_MAX_STORIES` stories in the digest order, up to
    `THESES_MAX_CLAIMS` claims each (the newest posts first), up to `THESES_HISTORY` latest
    theses. A `ref` is `"<post_id>:<claim_id>"`.
    """
    result: list[dict[str, Any]] = []
    for story in (digest.content or {}).get("stories") or []:
        if len(result) >= THESES_MAX_STORIES:
            break
        story_id = story.get("story_id") if isinstance(story, dict) else None
        if isinstance(story_id, bool) or not isinstance(story_id, int):
            continue
        positions = [p for p in story.get("positions") or [] if isinstance(p, dict)]
        if len({p.get("channel_id") for p in positions}) < THESES_MIN_CHANNELS:
            continue
        row = session.get(Story, story_id)
        if row is None:
            continue
        post_ids = {
            pid for p in positions for pid in p.get("post_ids") or [] if isinstance(pid, int)
        }
        claims = _story_claims(session, post_ids)
        if len({c["channel_id"] for c in claims}) < THESES_MIN_CHANNELS:
            continue
        theses = session.scalars(
            select(Thesis)
            .where(Thesis.story_id == story_id)
            .order_by(Thesis.updated_at.desc(), Thesis.id.desc())
            .limit(THESES_HISTORY)
        )
        result.append(
            {
                "story_id": story_id,
                "title": row.title,
                "claims": claims,
                "theses": [{"thesis_id": t.id, "text": t.text} for t in theses],
            }
        )
    return {"stories": result}


def _story_claims(session: Session, post_ids: set[int]) -> list[dict[str, Any]]:
    """Confirmed-quote claims of the current extractions of the posts, newest posts first.

    Posts of idle channels (`CHANNEL_IDLE_STATUSES`) give no claims.
    """
    if not post_ids:
        return []
    rows = session.execute(
        select(Post.id, Post.channel_id, Channel.side_code, Extraction.data)
        .join(Extraction, (Extraction.post_id == Post.id) & Extraction.is_current)
        .join(Channel, Channel.id == Post.channel_id)
        .where(Post.id.in_(post_ids), Channel.status.notin_(CHANNEL_IDLE_STATUSES))
        .order_by(Post.date.desc(), Post.id.desc())
    ).all()
    claims: list[dict[str, Any]] = []
    for post_id, channel_id, side_code, data in rows:
        for claim in (data or {}).get("claims") or []:
            if not isinstance(claim, dict) or claim.get("quote_ok") is not True:
                continue
            claim_id = claim.get("id")
            if claim_id in (None, "") or not claim.get("text"):
                continue
            claims.append(
                {
                    "ref": f"{post_id}:{claim_id}",
                    "channel_id": channel_id,
                    "side_code": side_code,
                    "kind": claim.get("kind"),
                    "text": claim["text"],
                }
            )
            if len(claims) >= THESES_MAX_CLAIMS:
                return claims
    return claims


def _refs(
    value: Any, known: dict[str, ClaimRef], story_id: int, warnings: list[str]
) -> list[ClaimRef]:
    """Refs of the list that belong to the story (no repeats); the others are dropped."""
    if not isinstance(value, list):
        return []
    result: dict[str, ClaimRef] = {}
    for ref in value:
        if isinstance(ref, str) and ref in known:
            result[ref] = known[ref]
        else:
            warnings.append(f"story {story_id}: foreign ref {ref!r} dropped")
    return list(result.values())


def parse_theses(data: Any, theses_input: dict[str, Any]) -> list[ParsedStory]:
    """Validate the model answer against the input; `ThesesSchemaError` if it is not usable.

    Dropped with a `log.warning` (the rest stays): a story not in the input (or repeated), a
    thesis with an empty text, a `ref` not among the claims of that story, a `ref` that is both
    in `support` and in `oppose` (dropped from both), a thesis with claims of fewer than
    `THESES_MIN_CHANNELS` channels, a repeated `thesis_id`, theses beyond
    `THESES_PER_STORY_MAX` per story. A `thesis_id` of another story counts as a new thesis.
    """
    if not isinstance(data, dict) or not isinstance(data.get("stories"), list):
        raise ThesesSchemaError('Ответ модели не является объектом {"stories": [...]}')
    story_inputs = {s["story_id"]: s for s in theses_input["stories"]}
    result: list[ParsedStory] = []
    seen_stories: set[int] = set()
    for item in data["stories"]:
        story_id = item.get("story_id") if isinstance(item, dict) else None
        if isinstance(story_id, bool) or story_id not in story_inputs or story_id in seen_stories:
            logger.warning("theses: story %r is not in the input (or repeated), dropped", story_id)
            continue
        seen_stories.add(story_id)
        story_input = story_inputs[story_id]
        known = {
            c["ref"]: ClaimRef(
                int(c["ref"].split(":", 1)[0]), c["ref"].split(":", 1)[1], c["channel_id"]
            )
            for c in story_input["claims"]
        }
        own_theses = {t["thesis_id"] for t in story_input["theses"]}
        theses: list[ParsedThesis] = []
        used_ids: set[int] = set()
        raw_theses = item.get("theses")
        for raw in raw_theses if isinstance(raw_theses, list) else []:
            if len(theses) >= THESES_PER_STORY_MAX:
                logger.warning("theses: story %s has more than %d theses", story_id, len(theses))
                break
            if not isinstance(raw, dict):
                continue
            text = raw.get("text")
            if not isinstance(text, str) or not text.strip():
                logger.warning("theses: story %s: thesis without text dropped", story_id)
                continue
            warnings: list[str] = []
            support = _refs(raw.get("support"), known, story_id, warnings)
            oppose = _refs(raw.get("oppose"), known, story_id, warnings)
            both = {r for r in support if r in oppose}
            if both:
                warnings.append(f"story {story_id}: {len(both)} ref(s) both support and oppose")
                support = [r for r in support if r not in both]
                oppose = [r for r in oppose if r not in both]
            for warning in warnings:
                logger.warning("theses: %s", warning)
            if len({r.channel_id for r in support + oppose}) < THESES_MIN_CHANNELS:
                logger.warning("theses: story %s: thesis of one channel dropped", story_id)
                continue
            thesis_id = raw.get("thesis_id")
            if isinstance(thesis_id, bool) or thesis_id not in own_theses:
                if thesis_id is not None:
                    logger.warning("theses: story %s: foreign thesis_id %r", story_id, thesis_id)
                thesis_id = None
            elif thesis_id in used_ids:
                logger.warning(
                    "theses: story %s: repeated thesis_id %r dropped", story_id, thesis_id
                )
                continue
            else:
                used_ids.add(thesis_id)
            theses.append(ParsedThesis(thesis_id, text.strip(), support, oppose))
        result.append(ParsedStory(story_id, theses))
    return result


def save_theses(session: Session, digest: Digest, parsed: list[ParsedStory], now: datetime) -> int:
    """Write theses and their claim links; returns the number of theses written. Only `flush`.

    A known `thesis_id` updates `text` and `updated_at`; a thesis without id whose text equals
    (after whitespace and case normalisation) a thesis of the story reuses it; otherwise a new
    one is created. Links go to `thesis_claims` by upsert (`stance` and `digest_id` are
    updated), so a repeat of the same digest creates no duplicates.
    """
    written = 0
    for story in parsed:
        existing = {
            t.id: t
            for t in session.scalars(select(Thesis).where(Thesis.story_id == story.story_id))
        }
        by_text = {_norm(t.text): t for t in existing.values()}
        for item in story.theses:
            thesis = existing.get(item.thesis_id) if item.thesis_id is not None else None
            if thesis is None:
                thesis = by_text.get(_norm(item.text))
            if thesis is None:
                thesis = Thesis(
                    story_id=story.story_id, text=item.text, created_at=now, updated_at=now
                )
                session.add(thesis)
                session.flush()
                existing[thesis.id] = thesis
            else:
                thesis.text = item.text
                thesis.updated_at = now
            by_text[_norm(thesis.text)] = thesis
            links = {
                (r.post_id, r.claim_id): {
                    "thesis_id": thesis.id,
                    "post_id": r.post_id,
                    "claim_local_id": r.claim_id,
                    "channel_id": r.channel_id,
                    "stance": stance,
                    "digest_id": digest.id,
                }
                for stance, refs in (("support", item.support), ("oppose", item.oppose))
                for r in refs
            }
            if links:
                stmt = insert(ThesisClaim).values(list(links.values()))
                session.execute(
                    stmt.on_conflict_do_update(
                        constraint="uq_thesis_claims_thesis_claim",
                        set_={"stance": stmt.excluded.stance, "digest_id": stmt.excluded.digest_id},
                    )
                )
            written += 1
    session.flush()
    return written


def _ask_model(
    session: Session,
    system: str,
    theses_input: dict[str, Any],
    llm: Callable[..., LLMResult],
) -> list[ParsedStory]:
    """Call the model; one retry after an unusable answer.

    Raises `ThesesSchemaError`/`LLMBadResponse` (after `MAX_ATTEMPTS`) and `LLMRejected` (no
    retry: the same request is rejected again). Gateway errors of other kinds propagate.
    """
    user = json.dumps(theses_input, ensure_ascii=False)
    last_error: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            result = llm(
                session,
                purpose="theses",
                priority="daily",
                system=system,
                user=user,
                items=len(theses_input["stories"]),
            )
        except LLMBadResponse as exc:
            last_error = exc
            logger.warning("theses: unusable answer (attempt %d): %s", attempt, exc)
            continue
        try:
            return parse_theses(result.data, theses_input)
        except ThesesSchemaError as exc:
            last_error = exc
            logger.warning("theses: schema error (attempt %d): %s", attempt, exc)
    assert last_error is not None
    raise last_error


def theses_step(
    session: Session,
    llm: Callable[..., LLMResult] = call_llm,
    now: datetime | None = None,
) -> int:
    """Build theses for the freshest digest. Returns 1 when the model's answer was saved.

    The first action is the `settings.theses_enabled` check: off (the default) -> 0, nothing
    read, no call. Only the newest digest created within `THESES_MAX_AGE` is taken, and only
    while `theses_at IS NULL` and `theses_attempts < MAX_RUNS`. A digest without a story that
    qualifies (`build_theses_input`) is closed (`theses_at = now`) without a call. An unusable
    answer (`LLMBadResponse`, schema, `LLMRejected`) counts a run: `theses_attempts` + 1 and
    `theses_error`; on the second one the digest is closed too, so the next ticks do not pay
    again. `BudgetExceeded`, `PeakHoursDeferred`, `LLMAuthError`, `LLMError` propagate; nothing
    is written and the counter does not grow. Commits.
    """
    if get_setting(session, THESES_ENABLED_KEY, False) is not True:
        return 0
    now = now or datetime.now(UTC)
    digest = _latest_digest(session, now)
    if digest is None or digest.theses_at is not None or digest.theses_attempts >= MAX_RUNS:
        return 0

    theses_input = build_theses_input(session, digest)
    if not theses_input["stories"]:
        digest.theses_at = now
        session.commit()
        logger.info("theses: digest %s has no story of two channels, closed", digest.id)
        return 0

    prompt = active_prompt(session, "theses")
    try:
        parsed = _ask_model(session, prompt.text, theses_input, llm)
    except (LLMBadResponse, LLMRejected, ThesesSchemaError) as exc:
        digest.theses_attempts += 1
        digest.theses_error = str(exc)[:ERROR_MAX]
        if digest.theses_attempts >= MAX_RUNS:
            digest.theses_at = now
        session.commit()
        logger.warning(
            "theses: digest %s failed (run %d of %d): %s",
            digest.id,
            digest.theses_attempts,
            MAX_RUNS,
            exc,
        )
        return 0

    count = save_theses(session, digest, parsed, now)
    digest.theses_at = now
    digest.theses_error = None
    session.commit()
    logger.info("theses: digest %s: %d theses saved", digest.id, count)
    return 1
