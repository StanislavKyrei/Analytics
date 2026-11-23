"""How far to trust a channel: shares of reposts, failed quotes and claim origins.

`channel_trust` reads only (no LLM): posts of the channel with `posts.date` in
`[now - TRUST_DAYS, now]` and the claims of their current extractions that are not `skip`.
Shares under `TRUST_MIN_POSTS` posts or `TRUST_MIN_CLAIMS` claims are marked `few_data`; the
counts are shown anyway. The forecast rating and calibration keep their own thresholds
(`MIN_RATED`, `CALIBRATION_MIN` in `core/forecasts.py`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import Extraction, Post
from core.extraction.schema import CLAIM_ORIGINS
from core.profile.stats import _share

TRUST_DAYS = 30
TRUST_MIN_CLAIMS = 20
TRUST_MIN_POSTS = 10
# Order of the origin shares; `None` = the model gave no origin (or an unknown one).
TRUST_ORIGINS: tuple[str | None, ...] = (*CLAIM_ORIGINS, None)


@dataclass(frozen=True)
class ChannelTrust:
    posts: int = 0
    reposts: int = 0
    repost_share: float = 0.0
    claims: int = 0
    quote_failed: int = 0
    quote_failed_share: float = 0.0
    confirmed: int = 0  # claims with `quote_ok is True`: the base of `origins`
    origins: dict[str | None, float] = field(
        default_factory=lambda: dict.fromkeys(TRUST_ORIGINS, 0.0)
    )
    few_data: bool = True


def channel_trust(session: Session, channel_id: int, now: datetime) -> ChannelTrust:
    """Trust shares of the channel over the last `TRUST_DAYS` days by `posts.date`.

    `posts` counts every post of the channel in the window, like `channel_stats` (skipped,
    deleted and in-base reposts included); `reposts` = `fwd_from_chat_id IS NOT NULL`.
    `claims` are dict items of `data["claims"]` of current extractions not `skip`;
    `quote_failed` = `quote_ok is not True`; `origins` are shares among `quote_ok is True` claims.
    """
    window = (
        Post.channel_id == channel_id,
        Post.date >= now - timedelta(days=TRUST_DAYS),
        Post.date <= now,
    )
    posts, reposts = session.execute(
        select(func.count(), func.count().filter(Post.fwd_from_chat_id.is_not(None))).where(*window)
    ).one()
    skipped = func.coalesce(Extraction.data["skip"].astext, "false") == "true"
    rows = session.scalars(
        select(Extraction.data)
        .join(Post, Post.id == Extraction.post_id)
        .where(*window, Extraction.is_current, ~skipped)
    ).all()

    claims = quote_failed = 0
    origin_counts = dict.fromkeys(TRUST_ORIGINS, 0)
    for data in rows:
        items = data.get("claims") if isinstance(data, dict) else None
        for claim in items if isinstance(items, list) else []:
            if not isinstance(claim, dict):
                continue
            claims += 1
            if claim.get("quote_ok") is not True:
                quote_failed += 1
                continue
            origin = claim.get("origin")
            origin_counts[origin if origin in CLAIM_ORIGINS else None] += 1
    confirmed = claims - quote_failed
    return ChannelTrust(
        posts=posts,
        reposts=reposts,
        repost_share=_share(reposts, posts),
        claims=claims,
        quote_failed=quote_failed,
        quote_failed_share=_share(quote_failed, claims),
        confirmed=confirmed,
        origins={key: _share(count, confirmed) for key, count in origin_counts.items()},
        few_data=claims < TRUST_MIN_CLAIMS or posts < TRUST_MIN_POSTS,
    )
