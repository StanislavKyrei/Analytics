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

CHANNEL_STATUSES = ("new", "review", "backfill", "active", "paused", "archived", "rejected")
# Idle channels: their posts go into no paid worker step (filter `Channel.status.notin_(...)`).
CHANNEL_IDLE_STATUSES = ("paused", "archived", "rejected")
CHANNEL_VERDICTS = ("confirmed", "partial", "not_confirmed")
# Collector account membership in the channel: desired (`want_*`) or actual state.
CHANNEL_SUBSCRIPTIONS = ("none", "want_join", "joined", "pending", "want_leave", "error")
POST_STATUSES = ("new", "skipped", "done", "error")
LLM_PRIORITIES = ("daily", "backfill")
PROMPT_KINDS = (
    "extraction",
    "metric_only",
    "digest",
    "channel_quick",
    "profile",
    "draft",
    "theses",
    "forecast_link",
    "outcome_hint",
    "channel_view",
)
THESIS_STANCES = ("support", "oppose")
EXTRACTION_REVIEWS = ("ok", "wrong")
FORECAST_OUTCOMES = ("yes", "no", "void")
FORECAST_POLARITIES = ("same", "opposite")
QUESTION_EDGE_KINDS = ("condition", "cause", "implies", "excludes", "refines")
QUESTION_EDGE_STATUSES = ("suggested", "confirmed", "rejected")
METRIC_TYPES = ("number", "scale", "boolean", "choice", "text", "list")
METRIC_STATUSES = ("draft", "active", "off")
METRIC_RUN_STATUSES = ("pending", "running", "done", "stopped")
DRAFT_STATUSES = ("draft", "approved", "publishing", "published")
TG_ACCOUNT_STATUSES = ("new", "code_sent", "password_needed", "authorized", "error", "disabled")
TG_TARGET_KINDS = ("publish", "notify")
LLM_PROVIDER_KINDS = ("deepseek", "openai_compat")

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
        CheckConstraint(
            _in_list("subscription", CHANNEL_SUBSCRIPTIONS), name="ck_channels_subscription"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # NULL until the worker resolves the username (or joins a private channel).
    tg_id: Mapped[int | None] = mapped_column(BigInteger)
    username: Mapped[str | None] = mapped_column(String)
    title: Mapped[str | None] = mapped_column(String)
    description: Mapped[str | None] = mapped_column(Text)
    lang: Mapped[str | None] = mapped_column(String)
    role_main: Mapped[str | None] = mapped_column(String)
    role_extra: Mapped[str | None] = mapped_column(String)
    purpose: Mapped[str | None] = mapped_column(Text)
    side: Mapped[str | None] = mapped_column(String)
    school: Mapped[str | None] = mapped_column(String)
    # Code from settings.sides (political side); NULL: not set.
    side_code: Mapped[str | None] = mapped_column(String)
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
    # Last pass that re-read recent posts (edits, deletions, reactions); NULL: never.
    last_recheck_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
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
    # Collector account membership (see CHANNEL_SUBSCRIPTIONS); error text is a fixed phrase.
    subscription: Mapped[str] = mapped_column(String, server_default="none")
    subscription_error: Mapped[str | None] = mapped_column(Text)
    # Last join/leave/invite-check call for this channel (hourly limit).
    subscription_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Account that joined; NULL: none or the account was deleted.
    subscribed_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("tg_accounts.id", ondelete="SET NULL", name="fk_channels_subscribed_account_id")
    )
    # Access hash from the account that joined or read the channel.
    access_hash: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# One non-rejected channel per username (case-insensitive).
Index(
    "uq_channels_username_live",
    func.lower(Channel.username),
    unique=True,
    postgresql_where=text("status <> 'rejected'"),
)
# One non-rejected channel per Telegram id; NULL never conflicts.
Index(
    "uq_channels_tg_id_live",
    Channel.tg_id,
    unique=True,
    postgresql_where=text("status <> 'rejected'"),
)


class ChannelInvite(Base):
    """Invite hash of a private channel, encrypted (core/secrets_box.py); closed to MCP."""

    __tablename__ = "channel_invites"

    id: Mapped[int] = mapped_column(primary_key=True)
    channel_id: Mapped[int] = mapped_column(
        ForeignKey("channels.id", ondelete="CASCADE"), unique=True
    )
    invite_enc: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Post(Base):
    __tablename__ = "posts"
    __table_args__ = (
        UniqueConstraint("channel_id", "tg_msg_id", name="uq_posts_channel_msg"),
        CheckConstraint(_in_list("status", POST_STATUSES), name="ck_posts_status"),
        Index("ix_posts_channel_date", "channel_id", "date"),
        Index("ix_posts_search", "search", postgresql_using="gin"),
        Index("ix_posts_digest_id", "digest_id"),
        Index("ix_posts_text_hash", "text_hash"),
        Index("ix_posts_origin_post_id", "origin_post_id"),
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
    # Message this one replies to (id in the same channel).
    reply_to_msg_id: Mapped[int | None] = mapped_column(Integer)
    # Album id: messages of one album share it.
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    # Kind of attached media (photo, video, ...); NULL: none or unknown.
    media_kind: Mapped[str | None] = mapped_column(String)
    # Total number of reactions at the last check.
    reactions: Mapped[int | None] = mapped_column(Integer)
    # The message was no longer found in Telegram at this moment (UTC); the row is kept.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The text changed after it was first saved (the old text is in post_versions).
    text_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # sha256 of the normalized text (see core.collector.store.text_hash); NULL: empty text.
    text_hash: Mapped[str | None] = mapped_column(String)
    # Root original post of a repost/forward (NULL: the post is original, "own").
    origin_post_id: Mapped[int | None] = mapped_column(ForeignKey("posts.id", ondelete="SET NULL"))
    is_backfill: Mapped[bool] = mapped_column(Boolean, server_default=false())
    status: Mapped[str] = mapped_column(String, server_default="new")
    # Reason of the 'error' status (NULL for other statuses).
    error: Mapped[str | None] = mapped_column(Text)
    # Digest that took this post (NULL: not yet in any digest).
    digest_id: Mapped[int | None] = mapped_column(ForeignKey("digests.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    search: Mapped[str] = mapped_column(TSVECTOR, Computed(SEARCH_EXPR, persisted=True))


class PostVersion(Base):
    """A previous text of a post, kept when the text was edited."""

    __tablename__ = "post_versions"
    __table_args__ = (Index("ix_post_versions_post_id", "post_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"))
    text: Mapped[str] = mapped_column(Text)
    # Telegram edit date of that text; NULL: unknown.
    edit_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LlmProvider(Base):
    """An OpenAI-compatible LLM API; the key is encrypted (NULL: no key in the database)."""

    __tablename__ = "llm_providers"
    __table_args__ = (
        CheckConstraint(_in_list("kind", LLM_PROVIDER_KINDS), name="ck_llm_providers_kind"),
        UniqueConstraint("name", name="uq_llm_providers_name"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String)
    base_url: Mapped[str] = mapped_column(String)
    api_key_enc: Mapped[str | None] = mapped_column(Text)
    is_enabled: Mapped[bool] = mapped_column(Boolean, server_default=true())
    last_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_check_result: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class LlmModel(Base):
    """A model of a provider: prices (USD per 1M tokens), peak hours, JSON mode, limits."""

    __tablename__ = "llm_models"
    __table_args__ = (
        UniqueConstraint("provider_id", "model_name", name="uq_llm_models_provider_model"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    provider_id: Mapped[int] = mapped_column(ForeignKey("llm_providers.id", ondelete="RESTRICT"))
    model_name: Mapped[str] = mapped_column(String)
    label: Mapped[str] = mapped_column(String)
    # {"input", "input_cached", "output", "peak_multiplier"}
    prices: Mapped[dict] = mapped_column(JSONB)
    # [start, end) hours UTC; [] means no peak.
    peak_hours_utc: Mapped[list] = mapped_column(JSONB, server_default=text("'[]'"))
    json_mode: Mapped[bool] = mapped_column(Boolean, server_default=true())
    max_output_tokens: Mapped[int | None] = mapped_column(Integer)
    is_enabled: Mapped[bool] = mapped_column(Boolean, server_default=true())
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class LlmUsage(Base):
    """One row per LLM call (successful or finally failed); used for the monthly budget."""

    __tablename__ = "llm_usage"
    __table_args__ = (
        CheckConstraint(_in_list("priority", LLM_PRIORITIES), name="ck_llm_usage_priority"),
        Index("ix_llm_usage_ts", "ts"),
        Index("ix_llm_usage_model_id", "model_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    purpose: Mapped[str] = mapped_column(String)
    priority: Mapped[str] = mapped_column(String)
    model: Mapped[str] = mapped_column(String)
    # NULL: the model was deleted or the row predates llm_models.
    model_id: Mapped[int | None] = mapped_column(ForeignKey("llm_models.id", ondelete="SET NULL"))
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
        CheckConstraint(_in_list("polarity", FORECAST_POLARITIES), name="ck_forecasts_polarity"),
        CheckConstraint(
            "question_id IS NULL OR polarity IS NOT NULL", name="ck_forecasts_question_polarity"
        ),
        Index("ix_forecasts_deadline", "deadline"),
        Index("ix_forecasts_post", "post_id"),
        Index("ix_forecasts_question_id", "question_id"),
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
    # Condition the forecast depends on ("if ...") and the author's hedge words, as in the post.
    condition: Mapped[str | None] = mapped_column(Text)
    hedge: Mapped[str | None] = mapped_column(Text)
    confidence_level: Mapped[int | None] = mapped_column(Integer)
    probability: Mapped[float | None] = mapped_column(Float)
    outcome: Mapped[str | None] = mapped_column(String)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Canonical question the forecast is linked to; `polarity` says whether the forecast
    # agrees with the question ("same") or states its opposite ("opposite").
    question_id: Mapped[int | None] = mapped_column(ForeignKey("questions.id"))
    polarity: Mapped[str | None] = mapped_column(String)
    link_attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    # Voided because its condition did not come true: the question outcome skips the forecast.
    condition_void: Mapped[bool] = mapped_column(Boolean, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Question(Base):
    """A canonical question that forecasts of different channels are linked to."""

    __tablename__ = "questions"
    __table_args__ = (
        CheckConstraint(_in_list("outcome", FORECAST_OUTCOMES), name="ck_questions_outcome"),
        Index("ix_questions_deadline", "deadline"),
        Index(
            "ix_questions_text_trgm",
            "text",
            postgresql_using="gin",
            postgresql_ops={"text": "gin_trgm_ops"},
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    text: Mapped[str] = mapped_column(Text)
    criterion: Mapped[str | None] = mapped_column(Text)
    deadline: Mapped[date | None] = mapped_column(Date)
    outcome: Mapped[str | None] = mapped_column(String)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # {"outcome": "yes" | "no" | "unclear", "post_ids": [...], "reason": ...} or {"error": ...}.
    hint: Mapped[dict | None] = mapped_column(JSONB)
    hint_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    merged_into_id: Mapped[int | None] = mapped_column(
        ForeignKey("questions.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class QuestionEdge(Base):
    """A directed edge between two questions: author's (from a post) or logical (suggested)."""

    __tablename__ = "question_edges"
    __table_args__ = (
        CheckConstraint(_in_list("kind", QUESTION_EDGE_KINDS), name="ck_question_edges_kind"),
        CheckConstraint(
            _in_list("status", QUESTION_EDGE_STATUSES), name="ck_question_edges_status"
        ),
        CheckConstraint("from_id <> to_id", name="ck_question_edges_not_self"),
        Index(
            "uq_question_edges_author",
            "from_id",
            "to_id",
            "kind",
            "post_id",
            unique=True,
            postgresql_where=text("post_id IS NOT NULL"),
        ),
        Index(
            "uq_question_edges_logic",
            "from_id",
            "to_id",
            "kind",
            unique=True,
            postgresql_where=text("post_id IS NULL"),
        ),
        Index("ix_question_edges_to_id", "to_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    from_id: Mapped[int] = mapped_column(ForeignKey("questions.id"))
    to_id: Mapped[int] = mapped_column(ForeignKey("questions.id"))
    kind: Mapped[str] = mapped_column(String)
    # Author's edge: the channel and the post it comes from; logical edge: both NULL.
    channel_id: Mapped[int | None] = mapped_column(ForeignKey("channels.id"))
    post_id: Mapped[int | None] = mapped_column(ForeignKey("posts.id"))
    status: Mapped[str] = mapped_column(String, server_default="suggested")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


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
    # {"stories": [...]}.
    content: Mapped[dict] = mapped_column(JSONB)
    # Set once the bot notification has been sent.
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cost_usd: Mapped[float] = mapped_column(Float, server_default="0")
    # Theses step: set on success or final refusal; attempts 0..2; last refusal reason.
    theses_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    theses_attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    theses_error: Mapped[str | None] = mapped_column(Text)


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
    # Channel the draft is published to; NULL if not chosen yet or the target was deleted.
    target_id: Mapped[int | None] = mapped_column(
        ForeignKey("tg_targets.id", ondelete="SET NULL", name="fk_drafts_target_id")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class TgAccount(Base):
    """A Telegram collector account. Secrets are encrypted (core/secrets_box.py)."""

    __tablename__ = "tg_accounts"
    __table_args__ = (
        CheckConstraint(_in_list("status", TG_ACCOUNT_STATUSES), name="ck_tg_accounts_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(Text)
    api_id: Mapped[int] = mapped_column(Integer)
    api_hash_enc: Mapped[str] = mapped_column(Text)
    # NULL for an account imported from .env.
    phone: Mapped[str | None] = mapped_column(Text)
    session_enc: Mapped[str | None] = mapped_column(Text)
    # Encrypted JSON between the login steps (session, phone_code_hash).
    login_state_enc: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="new")
    me: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=false())
    last_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# One active account; phone is unique (NULL does not conflict).
Index(
    "uq_tg_accounts_active",
    TgAccount.is_active,
    unique=True,
    postgresql_where=text("is_active"),
)
Index("uq_tg_accounts_phone", TgAccount.phone, unique=True)


class TgBot(Base):
    """A Bot API bot; the token is encrypted."""

    __tablename__ = "tg_bots"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(Text)
    token_enc: Mapped[str] = mapped_column(Text)
    username: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TgTarget(Base):
    """A chat the bot writes to: a publishing channel or a notification chat."""

    __tablename__ = "tg_targets"
    __table_args__ = (
        CheckConstraint(_in_list("kind", TG_TARGET_KINDS), name="ck_tg_targets_kind"),
        CheckConstraint("NOT is_default OR kind = 'publish'", name="ck_tg_targets_default_publish"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(Text)
    chat_id: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    bot_id: Mapped[int] = mapped_column(ForeignKey("tg_bots.id", ondelete="RESTRICT"))
    is_default: Mapped[bool] = mapped_column(Boolean, server_default=false())
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    check_result: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


Index("uq_tg_targets_kind_chat", TgTarget.kind, TgTarget.chat_id, unique=True)
# One default publishing target.
Index(
    "uq_tg_targets_default_publish",
    TgTarget.kind,
    unique=True,
    postgresql_where=text("is_default"),
)


class GoldItem(Base):
    """A hand-made reference extraction of one post; one per post."""

    __tablename__ = "gold_items"
    __table_args__ = (UniqueConstraint("post_id", name="uq_gold_items_post"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"))
    # The reference extraction (same shape as extractions.data).
    data: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'"))
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class GoldRun(Base):
    """One scored run of a prompt over the gold items."""

    __tablename__ = "gold_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    prompt_id: Mapped[int] = mapped_column(ForeignKey("prompts.id"))
    # NULL: the model was deleted; `model` keeps its name from LLMResult.model.
    model_id: Mapped[int | None] = mapped_column(ForeignKey("llm_models.id", ondelete="SET NULL"))
    model: Mapped[str] = mapped_column(String)
    # Number of posts in the run.
    items: Mapped[int] = mapped_column(Integer, server_default="0")
    scores: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'"))
    cost_usd: Mapped[float] = mapped_column(Float, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Story(Base):
    """A persistent story: the same `key` across digests continues one row."""

    __tablename__ = "stories"
    __table_args__ = (
        UniqueConstraint("key", name="uq_stories_key"),
        Index("ix_stories_last_seen_at", "last_seen_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String)
    title: Mapped[str] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class StoryPost(Base):
    """A post that appeared in a story's positions; `digest_id` is the digest that added it."""

    __tablename__ = "story_posts"
    __table_args__ = (
        UniqueConstraint("story_id", "post_id", name="uq_story_posts_story_post"),
        Index("ix_story_posts_post_id", "post_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    story_id: Mapped[int] = mapped_column(ForeignKey("stories.id"))
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"))
    digest_id: Mapped[int] = mapped_column(ForeignKey("digests.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Thesis(Base):
    """A statement about a story that channels support or oppose."""

    __tablename__ = "theses"
    __table_args__ = (Index("ix_theses_story_id", "story_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    story_id: Mapped[int] = mapped_column(ForeignKey("stories.id"))
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ThesisClaim(Base):
    """A claim of a post taking a stance on a thesis; upsert updates `stance` and `digest_id`."""

    __tablename__ = "thesis_claims"
    __table_args__ = (
        UniqueConstraint(
            "thesis_id", "post_id", "claim_local_id", name="uq_thesis_claims_thesis_claim"
        ),
        CheckConstraint(_in_list("stance", THESIS_STANCES), name="ck_thesis_claims_stance"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    thesis_id: Mapped[int] = mapped_column(ForeignKey("theses.id"))
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"))
    claim_local_id: Mapped[str] = mapped_column(String)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id"))
    stance: Mapped[str] = mapped_column(String)
    digest_id: Mapped[int] = mapped_column(ForeignKey("digests.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ChannelView(Base):
    """A weekly LLM view of one channel's positions; rows are only added (history)."""

    __tablename__ = "channel_views"
    __table_args__ = (Index("ix_channel_views_channel_created", "channel_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id"))
    period_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    period_to: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # {summary, theses, forecasts, tone, input_posts, left_posts}.
    content: Mapped[dict] = mapped_column(JSONB)
    model: Mapped[str] = mapped_column(String)
    snapshot_hash: Mapped[str] = mapped_column(ForeignKey("prompt_snapshots.hash"))
    cost_usd: Mapped[float] = mapped_column(Float, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
