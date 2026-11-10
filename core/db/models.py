from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from core.db.base import Base

CHANNEL_STATUSES = ("new", "review", "backfill", "active", "paused", "rejected")
CHANNEL_VERDICTS = ("confirmed", "partial", "not_confirmed")
POST_STATUSES = ("new", "skipped", "done", "error")
LLM_PRIORITIES = ("daily", "backfill")
PROMPT_KINDS = ("extraction", "metric_only", "digest", "channel_quick", "profile", "draft")
EXTRACTION_REVIEWS = ("ok", "wrong")
FORECAST_OUTCOMES = ("yes", "no", "void")
METRIC_TYPES = ("number", "scale", "boolean", "choice", "text", "list")
METRIC_STATUSES = ("draft", "active", "off")
METRIC_RUN_STATUSES = ("pending", "running", "done", "stopped")
DRAFT_STATUSES = ("draft", "approved", "published")

# Full-text search over both Russian and English stems (generated column).
SEARCH_EXPR = (
    "to_tsvector('russian'::regconfig, coalesce(text, '')) || "
    "to_tsvector('english'::regconfig, coalesce(text, ''))"
)


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[object] = mapped_column(JSONB)


class Channel(Base):
    __tablename__ = "channels"
    __table_args__ = (
        CheckConstraint(_in_list("status", CHANNEL_STATUSES), name="ck_channels_status"),
        CheckConstraint(
            f"profile_verdict IS NULL OR {_in_list('profile_verdict', CHANNEL_VERDICTS)}",
            name="ck_channels_profile_verdict",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # NULL until the worker resolves the username.
    tg_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    username: Mapped[str | None] = mapped_column(String)
    title: Mapped[str | None] = mapped_column(String)
    description: Mapped[str | None] = mapped_column(Text)
    lang: Mapped[str | None] = mapped_column(String)
    role_main: Mapped[str | None] = mapped_column(String)
    role_extra: Mapped[str | None] = mapped_column(String)
    purpose: Mapped[str | None] = mapped_column(Text)
    side: Mapped[str | None] = mapped_column(String)
    school: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, server_default="new")
    backfill_months: Mapped[int | None] = mapped_column(Integer)
    # Start of the period to load (UTC): history is read back to this moment.
    backfill_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Next history batch starts below this message id (0 = from the newest).
    backfill_offset_id: Mapped[int] = mapped_column(Integer, server_default="0")
    # Progress counters: messages processed so far / approximate total.
    backfill_done: Mapped[int] = mapped_column(Integer, server_default="0")
    backfill_total: Mapped[int | None] = mapped_column(Integer)
    last_msg_id: Mapped[int | None] = mapped_column(Integer)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)
    # True: the channel was added via "quick analysis" and waits in `review` before backfill.
    analyze_only: Mapped[bool] = mapped_column(Boolean, server_default=false())
    # Quick analysis result: model suggestions, message counts per period, text sample.
    quick: Mapped[dict | None] = mapped_column(JSONB)
    # Channel profile: SQL statistics and the model's structured answer.
    profile: Mapped[dict | None] = mapped_column(JSONB)
    profile_text: Mapped[str | None] = mapped_column(Text)
    profile_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Actual role versus the declared one (see CHANNEL_VERDICTS).
    profile_verdict: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# One non-rejected channel per username (case-insensitive).
Index(
    "uq_channels_username_live",
    func.lower(Channel.username),
    unique=True,
    postgresql_where=text("status <> 'rejected'"),
)


class Post(Base):
    __tablename__ = "posts"
    __table_args__ = (
        UniqueConstraint("channel_id", "tg_msg_id", name="uq_posts_channel_msg"),
        CheckConstraint(_in_list("status", POST_STATUSES), name="ck_posts_status"),
        Index("ix_posts_channel_date", "channel_id", "date"),
        Index("ix_posts_search", "search", postgresql_using="gin"),
        Index("ix_posts_digest_id", "digest_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id"))
    tg_msg_id: Mapped[int] = mapped_column(Integer)
    date: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    edit_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    text: Mapped[str | None] = mapped_column(Text)
    views: Mapped[int | None] = mapped_column(Integer)
    forwards: Mapped[int | None] = mapped_column(Integer)
    fwd_from_chat_id: Mapped[int | None] = mapped_column(BigInteger)
    fwd_from_msg_id: Mapped[int | None] = mapped_column(Integer)
    url: Mapped[str | None] = mapped_column(String)
    is_backfill: Mapped[bool] = mapped_column(Boolean, server_default=false())
    status: Mapped[str] = mapped_column(String, server_default="new")
    # Reason of the 'error' status (NULL for other statuses).
    error: Mapped[str | None] = mapped_column(Text)
    # Digest that took this post (NULL: not yet in any digest).
    digest_id: Mapped[int | None] = mapped_column(ForeignKey("digests.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    search: Mapped[str] = mapped_column(TSVECTOR, Computed(SEARCH_EXPR, persisted=True))


class LlmUsage(Base):
    """One row per LLM call (successful or finally failed); used for the monthly budget."""

    __tablename__ = "llm_usage"
    __table_args__ = (
        CheckConstraint(_in_list("priority", LLM_PRIORITIES), name="ck_llm_usage_priority"),
        Index("ix_llm_usage_ts", "ts"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    purpose: Mapped[str] = mapped_column(String)
    priority: Mapped[str] = mapped_column(String)
    model: Mapped[str] = mapped_column(String)
    # Input tokens without the cache hits; cached ones are counted separately.
    input_tokens: Mapped[int] = mapped_column(Integer, server_default="0")
    cached_tokens: Mapped[int] = mapped_column(Integer, server_default="0")
    output_tokens: Mapped[int] = mapped_column(Integer, server_default="0")
    cost_usd: Mapped[float] = mapped_column(Float, server_default="0")
    is_peak: Mapped[bool] = mapped_column(Boolean, server_default=false())
    ok: Mapped[bool] = mapped_column(Boolean, server_default=true())
    error: Mapped[str | None] = mapped_column(Text)
    # Number of posts in the call (for the average cost per post).
    items: Mapped[int | None] = mapped_column(Integer)


class Prompt(Base):
    """One version of a prompt text; exactly one version per kind is active."""

    __tablename__ = "prompts"
    __table_args__ = (
        UniqueConstraint("kind", "version", name="uq_prompts_kind_version"),
        CheckConstraint(_in_list("kind", PROMPT_KINDS), name="ck_prompts_kind"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String)
    version: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=false())
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# At most one active version per kind.
Index(
    "uq_prompts_active_kind",
    Prompt.kind,
    unique=True,
    postgresql_where=text("is_active"),
)


class PromptSnapshot(Base):
    """Assembled prompt prefix, stored once under its sha256 hash."""

    __tablename__ = "prompt_snapshots"

    hash: Mapped[str] = mapped_column(String, primary_key=True)
    text: Mapped[str] = mapped_column(Text)
    # The extraction prompt version the snapshot was built from (null if unknown).
    prompt_id: Mapped[int | None] = mapped_column(ForeignKey("prompts.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Extraction(Base):
    __tablename__ = "extractions"
    __table_args__ = (
        CheckConstraint(_in_list("review", EXTRACTION_REVIEWS), name="ck_extractions_review"),
        Index("ix_extractions_post", "post_id"),
        Index("ix_extractions_snapshot", "snapshot_hash"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"))
    snapshot_hash: Mapped[str] = mapped_column(ForeignKey("prompt_snapshots.hash"))
    model: Mapped[str] = mapped_column(String)
    data: Mapped[dict] = mapped_column(JSONB)
    quote_ok_share: Mapped[float | None] = mapped_column(Float)
    cost_usd: Mapped[float] = mapped_column(Float, server_default="0")
    is_current: Mapped[bool] = mapped_column(Boolean, server_default=true())
    review: Mapped[str | None] = mapped_column(String)
    review_note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# A post has at most one current extraction.
Index(
    "uq_extractions_current",
    Extraction.post_id,
    unique=True,
    postgresql_where=text("is_current"),
)


class Forecast(Base):
    __tablename__ = "forecasts"
    __table_args__ = (
        UniqueConstraint("extraction_id", "claim_local_id", name="uq_forecasts_extraction_claim"),
        CheckConstraint(_in_list("outcome", FORECAST_OUTCOMES), name="ck_forecasts_outcome"),
        Index("ix_forecasts_deadline", "deadline"),
        Index("ix_forecasts_post", "post_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"))
    extraction_id: Mapped[int] = mapped_column(ForeignKey("extractions.id"))
    # Claim id inside the extraction data ("c1", ...).
    claim_local_id: Mapped[str] = mapped_column(String)
    text: Mapped[str] = mapped_column(Text)
    deadline: Mapped[date | None] = mapped_column(Date)
    deadline_text: Mapped[str | None] = mapped_column(String)
    criterion: Mapped[str | None] = mapped_column(Text)
    confidence_level: Mapped[int | None] = mapped_column(Integer)
    probability: Mapped[float | None] = mapped_column(Float)
    outcome: Mapped[str | None] = mapped_column(String)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Metric(Base):
    """A metric defined by the author as text; instruction/type/params changes bump the version."""

    __tablename__ = "metrics"
    __table_args__ = (
        CheckConstraint(_in_list("type", METRIC_TYPES), name="ck_metrics_type"),
        CheckConstraint(_in_list("status", METRIC_STATUSES), name="ck_metrics_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String, unique=True)
    name: Mapped[str] = mapped_column(String)
    instruction: Mapped[str] = mapped_column(Text)
    type: Mapped[str] = mapped_column(String)
    params: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'"))
    # {"all": true} | {"roles": [...]} | {"channel_ids": [...]}
    applies_to: Mapped[dict] = mapped_column(JSONB, server_default=text("""'{"all": true}'"""))
    group_name: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, server_default="draft")
    version: Mapped[int] = mapped_column(Integer, server_default="1")
    # Earlier versions of instruction/type/params (never deleted).
    history: Mapped[list] = mapped_column(JSONB, server_default=text("'[]'"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MetricValue(Base):
    __tablename__ = "metric_values"
    __table_args__ = (
        UniqueConstraint(
            "post_id", "metric_id", "metric_version", name="uq_metric_values_post_metric_version"
        ),
        Index("ix_metric_values_metric", "metric_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"))
    metric_id: Mapped[int] = mapped_column(ForeignKey("metrics.id"))
    metric_version: Mapped[int] = mapped_column(Integer)
    value: Mapped[object] = mapped_column(JSONB)
    # NULL for values computed by a history run.
    extraction_id: Mapped[int | None] = mapped_column(ForeignKey("extractions.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MetricRun(Base):
    """A request to compute a metric over channel history (run with backfill priority)."""

    __tablename__ = "metric_runs"
    __table_args__ = (
        CheckConstraint(_in_list("status", METRIC_RUN_STATUSES), name="ck_metric_runs_status"),
        Index("ix_metric_runs_metric", "metric_id"),
        Index("ix_metric_runs_status", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    metric_id: Mapped[int] = mapped_column(ForeignKey("metrics.id"))
    metric_version: Mapped[int] = mapped_column(Integer)
    channel_ids: Mapped[list] = mapped_column(JSONB, server_default=text("'[]'"))
    # Lower bound of post dates; NULL means the whole history.
    since: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String, server_default="pending")
    # Number of posts sent to the model (not the number of saved values).
    done: Mapped[int] = mapped_column(Integer, server_default="0")
    total: Mapped[int] = mapped_column(Integer, server_default="0")
    cost_usd: Mapped[float] = mapped_column(Float, server_default="0")
    # Cursor over history, order (date desc, id desc): the last post of the last batch.
    cursor_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cursor_post_id: Mapped[int | None] = mapped_column(Integer)
    # Number of metric values actually saved by this run.
    values_saved: Mapped[int] = mapped_column(Integer, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Digest(Base):
    """A digest of stories built from posts of one period (twice a day)."""

    __tablename__ = "digests"
    __table_args__ = (Index("ix_digests_created_at", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    period_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    period_to: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # {"stories": [...]}, see docs/requests/P2.md, section "Сводка".
    content: Mapped[dict] = mapped_column(JSONB)
    # Set once the bot notification has been sent.
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cost_usd: Mapped[float] = mapped_column(Float, server_default="0")


class Draft(Base):
    """A channel post draft made from one digest story (several drafts per story are allowed)."""

    __tablename__ = "drafts"
    __table_args__ = (
        CheckConstraint(_in_list("status", DRAFT_STATUSES), name="ck_drafts_status"),
        Index("ix_drafts_digest", "digest_id"),
        Index("ix_drafts_status", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    digest_id: Mapped[int] = mapped_column(ForeignKey("digests.id"))
    # `key` of the story inside digests.content["stories"].
    story_key: Mapped[str] = mapped_column(String)
    text: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String, server_default="draft")
    # Id of the message in the author's channel, set on publishing.
    published_msg_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
