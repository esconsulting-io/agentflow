"""Declarative schema contract for every active tenant application table.

Alembic migration history owns physical schema evolution. This module mirrors
the resulting schema in ``Base.metadata`` for schema inspection and ORM-backed
runtime paths. A table belongs here even when its runtime access intentionally
uses bound raw SQL; ORM coverage does not require rewriting those query paths.
"""

from datetime import date, datetime
from decimal import Decimal
import json
from typing import Any, Literal, get_args
import uuid

import sqlalchemy as sa
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, declarative_base, mapped_column, relationship as orm_relationship
from sqlalchemy.sql import func

from config.agent_execution import DEFAULT_MAX_TURNS
from framework.agents.identity import MAIN_AGENT_NAME
from framework.database.base import (
    AGENT_TEXT_PART_TYPE,
    VISIBILITY_SUPPRESSING_FLAGS,
    VISIBILITY_TRUTHY_STRING_FLAG_VALUES,
    ConversationGrantAccessLevel,
    ConversationGrantGranteeType,
    WikiPageVersionOp,
)
from framework.database.nul_characters import replace_nul_characters_in_row
from framework.database.sql_managed_schema import declare_sql_managed_tables
from framework.goals.models import (
    GOAL_ACTIVE_CONTINUATION_STATUS_VALUES,
    GOAL_ACTOR_TYPE_VALUES,
    GOAL_CONTINUATION_STATUS_VALUES,
    GOAL_CONTINUATION_WAIT_KIND_VALUES,
    GOAL_CRITERION_STATUS_VALUES,
    GOAL_EVENT_TYPE_VALUES,
    GOAL_OPEN_STATUS_VALUES,
    GOAL_STATUS_VALUES,
)
from framework.knowledge.retrieval_mode import DEFAULT_RETRIEVAL_MODE, RetrievalMode

Base = declarative_base()
declare_sql_managed_tables(Base.metadata)

# Immutable cohort membership and checksum inputs captured by the budget cutover.
sa.Table(
    "budget_opening_receipts",
    Base.metadata,
    Column("usage_event_id", postgresql.UUID, ForeignKey("llm_usage_events.id"), primary_key=True),
)
sa.Table(
    "budget_opening_attempts",
    Base.metadata,
    Column("attempt_id", postgresql.UUID, ForeignKey("provider_attempt_evidence.attempt_id"), primary_key=True),
)
sa.Table(
    "budget_cutover_rebuild_receipts",
    Base.metadata,
    Column("run_id", postgresql.UUID, primary_key=True),
    Column("legacy_revision", BigInteger),
    Column("legacy_event_count", BigInteger),
    Column("legacy_settled_usd", sa.Numeric),
    Column("legacy_reserved_usd", sa.Numeric),
    Column("legacy_active_attempts", Integer),
)

# Retained attempt facts and append-only transitions, not delivery queue rows.
provider_attempt_evidence = sa.Table(
    "provider_attempt_evidence",
    Base.metadata,
    Column("attempt_id", postgresql.UUID, primary_key=True),
    Column("tenant_name", Text, nullable=False),
    Column("usage_event_key", Text, nullable=False, unique=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("phase", Text, nullable=False),
    Column("provider", Text, nullable=False),
    Column("model_name", Text, nullable=False),
    Column("budget_provider", Text),
    Column("budget_subject_key", Text),
    Column("attribution_subject_key", Text),
    Column("budget_period_start", sa.Date, nullable=False),
    Column("reserved_ceiling_usd", sa.Numeric),
    Column("evidence", JSONB, nullable=False),
    Column("evidence_digest", Text, nullable=False),
    CheckConstraint(
        "tenant_name <> '' AND tenant_name = btrim(tenant_name)", name="provider_attempt_evidence_tenant_name_check"
    ),
    CheckConstraint("usage_event_key <> ''", name="provider_attempt_evidence_usage_event_key_check"),
    CheckConstraint(
        "phase IN ('pre_dispatch', 'dispatchable', 'unknown', 'settled', 'rejected')",
        name="provider_attempt_evidence_phase_check",
    ),
    CheckConstraint(
        "reserved_ceiling_usd >= 0 AND reserved_ceiling_usd < 'Infinity'::numeric",
        name="provider_attempt_evidence_reserved_ceiling_usd_check",
    ),
    CheckConstraint("jsonb_typeof(evidence) = 'object'", name="provider_attempt_evidence_evidence_check"),
    CheckConstraint("evidence_digest ~ '^[0-9a-f]{64}$'", name="provider_attempt_evidence_evidence_digest_check"),
    Index(
        "provider_attempt_evidence_open_idx",
        "tenant_name",
        "created_at",
        "attempt_id",
        postgresql_where=sa.text("phase IN ('pre_dispatch', 'dispatchable', 'unknown')"),
    ),
    Index(
        "provider_attempt_evidence_funder_idx",
        "tenant_name",
        "budget_subject_key",
        "budget_period_start",
        "attempt_id",
    ),
    Index(
        "provider_attempt_human_budget_idx",
        "tenant_name",
        "budget_period_start",
        sa.text("(evidence #>> '{dispatch_evidence,funding,user_id}'::text[])"),
        postgresql_where=sa.text("evidence #>> '{dispatch_evidence,funding,principal_type}'='human'"),
    ),
    Index(
        "provider_attempt_run_budget_idx",
        "tenant_name",
        postgresql_where=sa.text("(evidence #>> '{dispatch_evidence,funding,run_budget,run_id}') IS NOT NULL"),
    ),
    Index(
        "provider_attempt_conversation_idx",
        sa.text("(evidence #>> '{dispatch_evidence,conversation_id}'::text[])"),
        postgresql_where=sa.text("evidence #>> '{dispatch_evidence,conversation_id}' IS NOT NULL"),
    ),
    Index(
        "provider_attempt_unresolved_funder_idx",
        "tenant_name",
        "budget_subject_key",
        "budget_period_start",
        "attempt_id",
        postgresql_where=sa.text("(phase = ANY (ARRAY['pre_dispatch'::text, 'dispatchable'::text, 'unknown'::text]))"),
    ),
)
provider_attempt_transitions = sa.Table(
    "provider_attempt_transitions",
    Base.metadata,
    Column(
        "attempt_id",
        postgresql.UUID,
        ForeignKey("provider_attempt_evidence.attempt_id", ondelete="RESTRICT"),
        primary_key=True,
    ),
    Column("phase", Text, primary_key=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("payload", JSONB, nullable=False),
    CheckConstraint(
        "phase IN ('dispatchable', 'unknown', 'settled', 'rejected')", name="provider_attempt_transitions_phase_check"
    ),
    CheckConstraint("jsonb_typeof(payload) = 'object'", name="provider_attempt_transitions_payload_check"),
    Index(
        "provider_attempt_transitions_call_id_idx",
        sa.text("(payload->>'call_id')"),
        postgresql_where=sa.text("payload->>'call_id' IS NOT NULL"),
    ),
)

# Rebuildable reporting derivatives. SQL workers replace a whole closed day;
# these are Tables rather than ORM entities because buckets have no row identity.
usage_summary_state = sa.Table(
    "usage_summary_state",
    Base.metadata,
    Column("tenant_name", Text, primary_key=True),
    Column("covered_before", sa.Date, nullable=False),
)
usage_summary_dirty = sa.Table(
    "usage_summary_dirty",
    Base.metadata,
    Column("id", BigInteger, sa.Identity(always=True), primary_key=True),
    Column("tenant_name", Text, nullable=False),
    Column("usage_day", sa.Date, nullable=False),
    Column("usage_hour", sa.DateTime(timezone=True), nullable=False),
    Index("usage_summary_dirty_day_idx", "tenant_name", "usage_day"),
    Index("usage_summary_dirty_hour_idx", "tenant_name", "usage_hour"),
)
usage_summary_daily = sa.Table(
    "usage_summary_daily",
    Base.metadata,
    Column("tenant_name", Text, nullable=False),
    Column("usage_day", sa.Date, nullable=False),
    Column("dimension", Text, nullable=False),
    Column("provider", Text),
    Column("model_name", Text),
    Column("user_id", Text),
    Column("principal_type", Text),
    Column("agent_id", Text),
    Column("agent_name", Text),
    Column("is_embedding", Boolean, nullable=False),
    Column("total_cost_usd", sa.Numeric, nullable=False),
    Column("input_tokens", sa.Numeric, nullable=False),
    Column("output_tokens", sa.Numeric, nullable=False),
    Column("cached_tokens", sa.Numeric, nullable=False),
    Column("cache_write_tokens", sa.Numeric, nullable=False),
    Column("reasoning_tokens", sa.Numeric, nullable=False),
    Column("requests", BigInteger, nullable=False),
    Column("failed_requests", BigInteger, nullable=False),
    Column("embedding_requests", BigInteger, nullable=False),
    Column("embedding_cost_usd", sa.Numeric, nullable=False),
    Column("budget_subject_key", Text),
    Column("projection_version", sa.SmallInteger, nullable=False, server_default=sa.text("1")),
    Column("attribution_subject_key", Text),
    Column("attribution_provider", Text),
    Column("attribution_subject_type", Text),
    Column("attribution_subject_id", Text),
    Column("budget_reporting_lineage", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
    CheckConstraint("dimension IN ('total', 'model', 'user', 'agent')", name="usage_summary_daily_dimension_check"),
    Index("usage_summary_daily_read_idx", "tenant_name", "dimension", "usage_day"),
    Index("usage_summary_daily_scope_idx", "tenant_name", "attribution_subject_key", "usage_day"),
    Index(
        "usage_summary_daily_obsolete_idx",
        "tenant_name",
        "usage_day",
        postgresql_where=sa.text("projection_version <> 2"),
    ),
)
usage_summary_hourly = sa.Table(
    "usage_summary_hourly",
    Base.metadata,
    *(
        Column(column.name, column.type, nullable=column.nullable, server_default=column.server_default)
        for column in usage_summary_daily.columns
    ),
    Column("usage_hour", sa.DateTime(timezone=True), nullable=False),
    CheckConstraint("dimension IN ('total', 'model', 'user', 'agent')", name="usage_summary_daily_dimension_check"),
    Index("usage_summary_hourly_read_idx", "tenant_name", "usage_hour"),
    Index("usage_summary_hourly_scope_idx", "tenant_name", "attribution_subject_key", "usage_hour"),
)
# These fields belong only to closed days. Historical hours are retired after daily publication.
usage_summary_daily.append_column(Column("duration_sum_ms", BigInteger))
usage_summary_daily.append_column(Column("duration_samples", BigInteger))
usage_summary_hour_state = sa.Table(
    "usage_summary_hour_state",
    Base.metadata,
    Column("tenant_name", Text, primary_key=True),
    Column("covered_before", sa.DateTime(timezone=True), nullable=False),
)


def _sql_string_values(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


class VECTOR(sa.types.UserDefinedType):
    """PostgreSQL pgvector type with an optional fixed dimension."""

    cache_ok = True

    def __init__(self, dimensions: int | None = None):
        self.dimensions = dimensions

    def get_col_spec(self, **_kw):  # type: ignore[override]
        return f"VECTOR({self.dimensions})" if self.dimensions is not None else "VECTOR"


class TSVECTOR(sa.types.UserDefinedType):
    """PostgreSQL tsvector type."""

    cache_ok = True

    def get_col_spec(self, **_kw):  # type: ignore[override]
        return "TSVECTOR"


class Agent(Base):
    """Agent table storing agent configurations."""

    __tablename__ = "agents"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    revision: Mapped[int] = mapped_column(sa.Integer, nullable=False, server_default="1")
    description: Mapped[str | None] = mapped_column(Text)
    icon: Mapped[str | None] = mapped_column(String(100))
    icon_type: Mapped[str] = mapped_column(String(50), nullable=False, server_default="heroicon")
    created_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)  # Auth0 user ID string
    # System agents are code-defined; non-system agents are UI/API-created.
    is_system_agent: Mapped[bool] = mapped_column(Boolean, default=True, server_default=sa.true(), nullable=False)
    sub_agent_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    llm_config: Mapped[Any] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=sa.text("'{}'::jsonb"),
    )
    memory_policy: Mapped[Any] = mapped_column(
        JSONB(none_as_null=True),
        nullable=False,
        server_default=sa.text(
            """'{"archival_auto_recall": false, "conversation_auto_recall": false, """
            """"min_score": 0.25, "archival_limit": 10, "conversation_limit": 1, """
            """"conversation_max_chars": 3000, "include_user_core": true, """
            """"include_agent_core": true}'::jsonb"""
        ),
    )
    additional_context: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True))
    retrieval_mode: Mapped[RetrievalMode] = mapped_column(
        String(16),
        nullable=False,
        server_default=DEFAULT_RETRIEVAL_MODE,
    )
    max_turns: Mapped[int] = mapped_column(
        Integer, default=DEFAULT_MAX_TURNS, nullable=False, server_default=str(DEFAULT_MAX_TURNS)
    )
    voice: Mapped[str] = mapped_column(String(50), default="default", server_default="default", nullable=False)
    style: Mapped[str] = mapped_column(String(50), default="default", server_default="default", nullable=False)
    verbosity: Mapped[str] = mapped_column(String(50), default="medium", server_default="medium", nullable=False)
    prompt_chips: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    kb_retrieval_options: Mapped[Any] = mapped_column(
        JSONB(none_as_null=True), server_default=sa.text("'{}'::jsonb"), nullable=False
    )
    keep_messages: Mapped[int] = mapped_column(Integer, default=5, server_default="5", nullable=False)
    extra_metadata: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=sa.true(), nullable=False)
    available: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=sa.true())

    # Relationships
    conversations = orm_relationship("Conversation", back_populates="agent", passive_deletes=True)

    # Indexes
    __table_args__ = (
        CheckConstraint("revision > 0", name="ck_agents_revision"),
        CheckConstraint("retrieval_mode IN ('automatic', 'tool_calls', 'both')", name="ck_agents_retrieval_mode"),
        CheckConstraint(f"available OR name <> '{MAIN_AGENT_NAME}'", name="ck_agents_main_agent_available"),
        CheckConstraint("jsonb_typeof(llm_config) = 'object'", name="ck_agents_llm_config_jsonb_type"),
        CheckConstraint(
            "additional_context IS NULL OR jsonb_typeof(additional_context) = 'object'",
            name="ck_agents_additional_context_jsonb_type",
        ),
        CheckConstraint(
            "extra_metadata IS NULL OR jsonb_typeof(extra_metadata) = 'object'",
            name="ck_agents_extra_metadata_jsonb_type",
        ),
        Index("idx_agents_name", "name"),
        Index("idx_agents_icon_type", "icon_type"),
        Index("idx_agents_is_active", "is_active"),
        Index("idx_agents_created_at", "created_at"),
        Index("idx_agents_system_agent", "is_system_agent"),
        Index("idx_agents_created_by", "created_by_user_id"),
    )


class AgentLabSourceChange(Base):
    __tablename__ = "agent_lab_source_changes"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(255), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    request_id: Mapped[str] = mapped_column(UUID(as_uuid=False), nullable=False)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    session_id: Mapped[str] = mapped_column(String(255), nullable=False)
    candidate_id: Mapped[str] = mapped_column(String(255), nullable=False)
    message_id: Mapped[str] = mapped_column(String(255), nullable=False)
    before_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    after_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    before_configuration: Mapped[Any] = mapped_column(JSONB, nullable=False)
    after_configuration: Mapped[Any] = mapped_column(JSONB, nullable=False)
    before_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    after_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    validation: Mapped[Any] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    rollback_request_id: Mapped[str | None] = mapped_column(UUID(as_uuid=False))
    rolled_back_by_user_id: Mapped[str | None] = mapped_column(String(255))
    rolled_back_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rollback_revision: Mapped[int | None] = mapped_column(Integer)
    __table_args__ = (
        CheckConstraint(
            "before_revision > 0 AND after_revision > before_revision", name="ck_lab_source_change_revision"
        ),
        CheckConstraint(
            "(rollback_request_id IS NULL AND rolled_back_by_user_id IS NULL AND rolled_back_at IS NULL "
            "AND rollback_revision IS NULL) OR (rollback_request_id IS NOT NULL AND rolled_back_by_user_id IS NOT NULL "
            "AND rolled_back_at IS NOT NULL AND rollback_revision IS NOT NULL AND rollback_revision > after_revision)",
            name="ck_lab_source_change_rollback",
        ),
        UniqueConstraint("agent_id", "request_id", name="uq_lab_source_change_request"),
        Index("idx_lab_source_changes_agent_created", "agent_id", "created_at", "id"),
        Index("idx_lab_source_changes_session", "session_id", "created_at", "id"),
    )


class EvaluationQuestionSet(Base):
    """Reusable ordered questions and expected answers owned by one user."""

    __tablename__ = "evaluation_question_sets"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    eval_environment: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)

    questions = orm_relationship(
        "EvaluationQuestionSetItem",
        back_populates="question_set",
        cascade="all, delete-orphan",
        order_by="EvaluationQuestionSetItem.position",
    )
    __table_args__ = (
        Index("idx_evaluation_question_sets_owner_updated", "owner_user_id", "updated_at"),
        Index("idx_evaluation_question_sets_created", sa.text("created_at DESC"), sa.text("id DESC")),
    )


class EvaluationQuestionSetCreateReceipt(Base):
    """Reserve a create key in a tenant's database, including after the set is deleted."""

    __tablename__ = "evaluation_question_set_create_receipts"

    owner_user_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    question_set_id: Mapped[str | None] = mapped_column(
        String(255),
        ForeignKey("evaluation_question_sets.id", ondelete="SET NULL", deferrable=True, initially="DEFERRED"),
    )
    __table_args__ = (UniqueConstraint("question_set_id", name="uq_question_set_create_receipt_set"),)


class EvaluationQuestionSetItem(Base):
    """One ordered question in a reusable question set: its user turns, each with the answer it is judged against."""

    __tablename__ = "evaluation_question_set_items"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    question_set_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("evaluation_question_sets.id", ondelete="CASCADE"),
        nullable=False,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    # Ordered ``[{"question": ..., "expected_answer": ...}]``; a candidate answers every turn in one conversation.
    turns: Mapped[Any] = mapped_column(JSONB, nullable=False)
    scenario_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    eval_environment: Mapped[str | None] = mapped_column(String(255), nullable=True)
    tool_mocks: Mapped[Any] = mapped_column(JSONB, nullable=False, default=list, server_default=sa.text("'[]'::jsonb"))
    tool_effects_mode: Mapped[Literal["live", "isolated"] | None] = mapped_column(String(16), nullable=True)

    question_set = orm_relationship("EvaluationQuestionSet", back_populates="questions")

    __table_args__ = (
        UniqueConstraint("question_set_id", "position", name="uq_evaluation_question_set_items_position"),
        CheckConstraint(
            "tool_effects_mode IN ('live','isolated')", name="evaluation_question_set_items_effects_mode_check"
        ),
    )


class EvaluationRun(Base):
    """Durable parent record for one evaluation matrix execution."""

    __tablename__ = "evaluation_runs"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    owner_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="queued")
    active_job_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    question_set_ids: Mapped[Any] = mapped_column(JSONB, nullable=False, default=list)
    trials_per_question: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    source_evaluation: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    agent_configuration: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    max_cost_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric(18, 8), nullable=True)
    # The judge the run's judge attempts dispatch with, reruns included; a re-judge may name another.
    judge_model_id: Mapped[str] = mapped_column(String(255), nullable=False)
    judge_reasoning: Mapped[Any] = mapped_column(JSONB, nullable=False)
    judge_request_overrides: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)

    questions = orm_relationship(
        "EvaluationQuestion",
        back_populates="run",
        cascade="all, delete-orphan",
        order_by="EvaluationQuestion.position",
    )

    __table_args__ = (
        CheckConstraint(r"name IS NULL OR name ~ '\S'", name="check_evaluation_run_name"),
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed', 'cancelled')",
            name="check_evaluation_run_status",
        ),
        CheckConstraint("max_cost_usd > 0", name="check_evaluation_run_max_cost_positive"),
        CheckConstraint("trials_per_question BETWEEN 1 AND 5", name="check_evaluation_run_trials"),
        CheckConstraint(
            "source_evaluation->>'trials_per_question' IS NULL OR "
            "trials_per_question = (source_evaluation->>'trials_per_question')::integer",
            name="check_evaluation_run_trial_link",
        ),
        Index(
            "idx_evaluation_runs_lab_session",
            sa.text("(source_evaluation ->> 'session_id')"),
            postgresql_where=sa.text("source_evaluation IS NOT NULL"),
        ),
        Index("idx_evaluation_runs_owner_created", "owner_user_id", "created_at"),
        Index(
            "idx_evaluation_runs_public_created",
            sa.text("created_at DESC"),
            sa.text("id DESC"),
            postgresql_where=sa.text("(agent_configuration ->> 'skill_preview') IS NULL"),
        ),
    )


class EvaluationRequestReceipt(Base):
    __tablename__ = "evaluation_request_receipts"

    tenant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.false())
    run_id: Mapped[str | None] = mapped_column(String(255), ForeignKey("evaluation_runs.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")
    )
    __table_args__ = (
        CheckConstraint(
            "length(idempotency_key)>0 AND idempotency_key=btrim(idempotency_key)", name="ck_eval_request_key"
        ),
        CheckConstraint("length(tenant_id)>0", name="ck_eval_request_tenant"),
        CheckConstraint(
            "(request_fingerprint IS NOT NULL AND request_fingerprint ~ '^[0-9a-f]{64}$') "
            "OR (request_fingerprint IS NULL AND cancel_requested AND run_id IS NULL)",
            name="ck_eval_request_fingerprint",
        ),
        UniqueConstraint("run_id", name="uq_eval_request_run"),
    )


class EvaluationQuestion(Base):
    """One question in an evaluation run."""

    __tablename__ = "evaluation_questions"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("evaluation_runs.id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    turns: Mapped[Any] = mapped_column(JSONB, nullable=False)
    scenario_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    eval_environment: Mapped[str | None] = mapped_column(String(255), nullable=True)
    tool_mocks: Mapped[Any] = mapped_column(JSONB, nullable=False, default=list, server_default=sa.text("'[]'::jsonb"))
    tool_effects_mode: Mapped[Literal["live", "isolated"] | None] = mapped_column(String(16), nullable=True)

    run = orm_relationship("EvaluationRun", back_populates="questions")
    candidate_attempts = orm_relationship(
        "EvaluationCandidateAttempt",
        back_populates="question",
        cascade="all, delete-orphan",
        order_by="EvaluationCandidateAttempt.candidate_position, EvaluationCandidateAttempt.attempt_number, "
        "EvaluationCandidateAttempt.id",
    )

    __table_args__ = (
        UniqueConstraint("run_id", "position", name="uq_evaluation_questions_run_position"),
        CheckConstraint("tool_effects_mode IN ('live','isolated')", name="evaluation_questions_effects_mode_check"),
        Index("idx_evaluation_questions_run", "run_id", "position"),
    )


class EvaluationCandidateAttempt(Base):
    """One model candidate execution by one agent for one evaluation question."""

    __tablename__ = "evaluation_candidate_attempts"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    question_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("evaluation_questions.id", ondelete="CASCADE"), nullable=False
    )
    agent_id: Mapped[str] = mapped_column(String(255), nullable=False)
    model_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reasoning: Mapped[Any] = mapped_column(
        JSONB, nullable=False, server_default=sa.text('\'{"mode": "omitted"}\'::jsonb')
    )
    request_overrides: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    candidate_position: Mapped[int] = mapped_column(Integer, nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    conversation_id: Mapped[str | None] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True
    )
    candidate_answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="pending")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The 1-based turn whose chat the worker recorded the failure at; null for a completed or never-started attempt.
    failed_turn: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)

    question = orm_relationship("EvaluationQuestion", back_populates="candidate_attempts")
    judge_attempts = orm_relationship(
        "EvaluationJudgeAttempt",
        back_populates="candidate_attempt",
        cascade="all, delete-orphan",
        order_by="EvaluationJudgeAttempt.attempt_number, EvaluationJudgeAttempt.id",
    )

    __table_args__ = (
        CheckConstraint("attempt_number >= 1", name="check_evaluation_attempt_number"),
        CheckConstraint("failed_turn >= 1", name="check_evaluation_attempt_failed_turn"),
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'unknown', 'not_run')",
            name="check_evaluation_attempt_status",
        ),
        UniqueConstraint(
            "question_id",
            "candidate_position",
            "attempt_number",
            name="uq_evaluation_candidate_attempt_position_number",
        ),
        Index("idx_evaluation_candidate_attempts_question", "question_id", "candidate_position", "attempt_number"),
    )


class EvaluationJudgeReview(Base):
    __tablename__ = "evaluation_judge_reviews"

    judge_attempt_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("evaluation_judge_attempts.id", ondelete="CASCADE"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    annotator_id: Mapped[str] = mapped_column(String(255), nullable=False)
    verdict: Mapped[str] = mapped_column(String(4), nullable=False)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    __table_args__ = (
        CheckConstraint("revision > 0 AND verdict IN ('pass', 'fail')", name="ck_evaluation_judge_review"),
    )


class EvaluationJudgeAttempt(Base):
    """One structured judge execution for one candidate attempt."""

    __tablename__ = "evaluation_judge_attempts"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    candidate_attempt_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("evaluation_candidate_attempts.id", ondelete="CASCADE"),
        nullable=False,
    )
    judge_agent_id: Mapped[str] = mapped_column(String(255), nullable=False)
    # The exact judge this attempt dispatches with: the run's judge, or a re-judge's override.
    model_id: Mapped[str] = mapped_column(String(255), nullable=False)
    reasoning: Mapped[Any] = mapped_column(JSONB, nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    conversation_id: Mapped[str | None] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="pending")
    verdict: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    # One ``{"turn", "verdict", "reason"}`` per question turn, in turn order; set with the verdict.
    turn_verdicts: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    # Null identifies historical or older-producer attempts whose judge contract was not retained.
    judge_contract: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)

    candidate_attempt = orm_relationship("EvaluationCandidateAttempt", back_populates="judge_attempts")

    __table_args__ = (
        CheckConstraint(
            "judge_contract IS NULL OR jsonb_typeof(judge_contract) = 'object'",
            name="check_evaluation_judge_contract_object",
        ),
        CheckConstraint("attempt_number >= 1", name="check_evaluation_judge_attempt_number"),
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'unknown', 'not_run')",
            name="check_evaluation_judge_attempt_status",
        ),
        UniqueConstraint(
            "candidate_attempt_id",
            "judge_agent_id",
            "model_id",
            "attempt_number",
            name="uq_evaluation_judge_attempt_candidate_agent_model_number",
        ),
        Index("idx_evaluation_judge_attempts_candidate", "candidate_attempt_id", "attempt_number"),
    )


class EvaluationEnvironmentSession(Base):
    """Sparse mutable state for one tenant-local evaluation conversation."""

    __tablename__ = "evaluation_environment_sessions"

    conversation_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    eval_environment: Mapped[str] = mapped_column(String(255), nullable=False)
    environment_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    next_interaction: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    state_updates: Mapped[Any] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("next_interaction >= 0", name="check_evaluation_environment_next_interaction"),
        CheckConstraint(
            "jsonb_typeof(state_updates) = 'object'",
            name="check_evaluation_environment_state_updates_object",
        ),
    )


class Conversation(Base):
    """Conversation table storing chat sessions."""

    __tablename__ = "conversations"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)  # Auth0 user ID string
    title: Mapped[str | None] = mapped_column(String(500))
    agent_id: Mapped[str | None] = mapped_column(String(255), ForeignKey("agents.id", ondelete="SET NULL"))
    extra_metadata: Mapped[Any] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb")
    )
    origin_type: Mapped[str] = mapped_column(String(255), nullable=False)
    origin_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    origin_metadata: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    scope_partition_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    creation_scope: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    # Bumped only when a user-visible part (user message, final assistant text)
    # lands. Distinct from ``updated_at`` — which bumps on every part insert —
    # so the SPA's unread-dot comparison ignores tool/system/sub-agent churn.
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=sa.true())
    replay_version: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    append_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    structural_version: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    next_conversation_part_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    total_cost_usd: Mapped[Decimal] = mapped_column(sa.Numeric(), nullable=False, server_default=sa.text("0"))

    # Relationships
    agent = orm_relationship("Agent", back_populates="conversations")
    conversation_parts = orm_relationship(
        "ConversationPart", back_populates="conversation", cascade="all, delete-orphan"
    )
    conversation_runs = orm_relationship("ConversationRun", back_populates="conversation", cascade="all, delete-orphan")
    conversation_markers = orm_relationship(
        "ConversationMarker",
        back_populates="conversation",
        cascade="all, delete-orphan",
    )
    conversation_grants = orm_relationship(
        "ConversationGrant",
        back_populates="conversation",
        cascade="all, delete-orphan",
    )
    conversation_user_states = orm_relationship(
        "ConversationUserState",
        back_populates="conversation",
        cascade="all, delete-orphan",
    )
    conversation_context_refs = orm_relationship(
        "ConversationContextRef",
        back_populates="conversation",
        cascade="all, delete-orphan",
    )
    goal_runs = orm_relationship("GoalRun", back_populates="conversation", cascade="all, delete-orphan")
    goal_events = orm_relationship("GoalEvent", back_populates="conversation", cascade="all, delete-orphan")
    goal_continuations = orm_relationship(
        "GoalContinuation",
        back_populates="conversation",
        cascade="all, delete-orphan",
    )
    # Cost / token-spend audit rows outlive the conversation: deleting a
    # conversation nulls ``execution_metrics.conversation_id`` (FK
    # ``ondelete=SET NULL``) instead of cascading the rows away, matching the
    # ``execution_metrics`` audit-survival invariant.
    execution_metrics = orm_relationship("ExecutionMetric", back_populates="conversation", passive_deletes=True)
    attachments = orm_relationship("Attachment", back_populates="conversation", cascade="all, delete-orphan")

    # Indexes
    __table_args__ = (
        CheckConstraint("jsonb_typeof(extra_metadata) = 'object'", name="check_conversations_extra_metadata_object"),
        CheckConstraint("total_cost_usd >= 0", name="check_conversations_total_cost_non_negative"),
        CheckConstraint(
            "origin_type IN ("
            "'user_chat', "
            "'embedded_chat', "
            "'workflow_chat', "
            "'system_chat', "
            "'agent_chat', "
            "'direct_tool_chat', "
            "'direct_sub_agent_chat', "
            "'slack_thread', "
            "'teams_thread', "
            "'agent_lab', "
            "'experiment'"
            ")",
            name="check_conversation_origin_type",
        ),
        Index("idx_conversations_agent_id", "agent_id"),
        Index("idx_conversations_created_at", "created_at"),
        Index(
            "idx_conversations_cursor",
            sa.text("updated_at DESC"),
            sa.text("id DESC"),
            postgresql_where=sa.text("is_active"),
        ),
        Index(
            "idx_conversations_partition_cursor",
            "scope_partition_key",
            sa.text("updated_at DESC"),
            sa.text("id DESC"),
            postgresql_where=sa.text("is_active"),
        ),
        Index(
            "conversation_topic_eligible_idx",
            "last_message_at",
            "id",
            postgresql_where=sa.text("is_active AND owner_user_id IS NOT NULL AND scope_partition_key IS NULL"),
        ),
        Index("idx_conversations_is_active", "is_active"),
        Index("idx_conversations_owner_user_id", "owner_user_id"),
        Index("idx_conversations_owner_updated", "owner_user_id", "updated_at"),
        Index("idx_conversations_origin_type", "origin_type"),
        Index(
            "uq_teams_thread_origin",
            "origin_id",
            unique=True,
            postgresql_where=sa.text("origin_type = 'teams_thread'"),
        ),
        Index(
            "idx_conversations_scope_partition_key",
            "scope_partition_key",
            postgresql_where=sa.text("scope_partition_key IS NOT NULL"),
        ),
        Index(
            "idx_conversations_origin_lookup",
            "origin_type",
            "origin_id",
            postgresql_where=sa.text("origin_id IS NOT NULL"),
        ),
        Index(
            "ix_conversations_owner_origin_origin_id",
            "owner_user_id",
            "origin_type",
            "origin_id",
            sa.text("coalesce(scope_partition_key, '')"),
            unique=True,
            postgresql_where=sa.text("origin_id IS NOT NULL"),
        ),
    )


class GoalRun(Base):
    """Durable user-authored goal attached to a conversation."""

    __tablename__ = "goal_runs"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    created_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    objective: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="in_progress")
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="1")
    transition_event_part_id: Mapped[str | None] = mapped_column(
        String(255), ForeignKey("conversation_parts.id", ondelete="SET NULL"), nullable=True
    )
    current_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    current_status_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    extra_metadata: Mapped[Any] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    conversation = orm_relationship("Conversation", back_populates="goal_runs")
    criteria = orm_relationship("GoalCriterion", back_populates="goal", cascade="all, delete-orphan")
    events = orm_relationship("GoalEvent", back_populates="goal", cascade="all, delete-orphan")
    continuations = orm_relationship("GoalContinuation", back_populates="goal", cascade="all, delete-orphan")

    __table_args__ = (
        Index(
            "idx_goal_transition_part",
            "transition_event_part_id",
            unique=True,
            postgresql_where=sa.text("(transition_event_part_id IS NOT NULL)"),
        ),
        Index(
            "idx_goal_transition_pending",
            "created_at",
            "id",
            postgresql_where=sa.text("(transition_event_part_id IS NULL)"),
        ),
        CheckConstraint("btrim(objective) <> ''", name="check_goal_runs_objective_nonempty"),
        CheckConstraint("version >= 1", name="check_goal_runs_version_positive"),
        CheckConstraint(
            f"status IN ({_sql_string_values(GOAL_STATUS_VALUES)})",
            name="check_goal_runs_status",
        ),
        CheckConstraint("jsonb_typeof(extra_metadata) = 'object'", name="check_goal_runs_metadata_object"),
        Index("idx_goal_runs_conversation", "conversation_id"),
        Index("idx_goal_runs_status", "status"),
        Index(
            "idx_goal_runs_active_deadline",
            "deadline_at",
            # allow[QRY-5/formatted-sql:module-constant]: goal status tuples are literal module constants
            postgresql_where=sa.text(
                f"deadline_at IS NOT NULL AND archived_at IS NULL "
                f"AND status IN ({_sql_string_values(GOAL_OPEN_STATUS_VALUES)})"
            ),
        ),
        Index(
            "uq_goal_runs_one_open_per_conversation",
            "conversation_id",
            unique=True,
            # allow[QRY-5/formatted-sql:module-constant]: goal status tuples are literal module constants
            postgresql_where=sa.text(
                f"status IN ({_sql_string_values(GOAL_OPEN_STATUS_VALUES)}) AND archived_at IS NULL"
            ),
        ),
    )


class GoalCriterion(Base):
    """Acceptance criterion for a goal."""

    __tablename__ = "goal_criteria"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    goal_id: Mapped[str] = mapped_column(String(255), ForeignKey("goal_runs.id", ondelete="CASCADE"), nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="pending")
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence: Mapped[Any] = mapped_column(JSONB, nullable=False, default=list, server_default=sa.text("'[]'::jsonb"))
    extra_metadata: Mapped[Any] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )

    goal = orm_relationship("GoalRun", back_populates="criteria")

    __table_args__ = (
        CheckConstraint("btrim(title) <> ''", name="check_goal_criteria_title_nonempty"),
        CheckConstraint("ordinal >= 0", name="check_goal_criteria_ordinal_nonnegative"),
        CheckConstraint(
            f"status IN ({_sql_string_values(GOAL_CRITERION_STATUS_VALUES)})",
            name="check_goal_criteria_status",
        ),
        CheckConstraint("jsonb_typeof(evidence) = 'array'", name="check_goal_criteria_evidence_array"),
        CheckConstraint("jsonb_typeof(extra_metadata) = 'object'", name="check_goal_criteria_metadata_object"),
        Index("idx_goal_criteria_goal", "goal_id"),
        Index("uq_goal_criteria_goal_ordinal", "goal_id", "ordinal", unique=True),
    )


class GoalEvent(Base):
    """Append-only audit/event row for goal progress."""

    __tablename__ = "goal_events"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    goal_id: Mapped[str] = mapped_column(String(255), ForeignKey("goal_runs.id", ondelete="CASCADE"), nullable=False)
    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    from_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    from_version: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    to_version: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    source_event_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    payload: Mapped[Any] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb"))
    evidence: Mapped[Any] = mapped_column(JSONB, nullable=False, default=list, server_default=sa.text("'[]'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )

    goal = orm_relationship("GoalRun", back_populates="events")
    conversation = orm_relationship("Conversation", back_populates="goal_events")

    __table_args__ = (
        CheckConstraint("sequence >= 1", name="check_goal_events_sequence_positive"),
        CheckConstraint(
            f"event_type IN ({_sql_string_values(GOAL_EVENT_TYPE_VALUES)})",
            name="check_goal_events_event_type",
        ),
        CheckConstraint(
            f"actor_type IN ({_sql_string_values(GOAL_ACTOR_TYPE_VALUES)})", name="check_goal_events_actor_type"
        ),
        CheckConstraint(
            f"(from_status IS NULL OR from_status IN ({_sql_string_values(GOAL_STATUS_VALUES)})) "
            f"AND (to_status IS NULL OR to_status IN ({_sql_string_values(GOAL_STATUS_VALUES)}))",
            name="check_goal_events_status_values",
        ),
        CheckConstraint("from_version IS NULL OR from_version >= 1", name="check_goal_events_from_version"),
        CheckConstraint("to_version IS NULL OR to_version >= 1", name="check_goal_events_to_version"),
        CheckConstraint("jsonb_typeof(payload) = 'object'", name="check_goal_events_payload_object"),
        CheckConstraint("jsonb_typeof(evidence) = 'array'", name="check_goal_events_evidence_array"),
        Index("uq_goal_events_goal_sequence", "goal_id", "sequence", unique=True),
        Index("idx_goal_events_conversation_created", "conversation_id", "created_at"),
        Index(
            "uq_goal_events_goal_idempotency_key",
            "goal_id",
            "idempotency_key",
            unique=True,
            postgresql_where=sa.text("idempotency_key IS NOT NULL"),
        ),
        Index(
            "idx_goal_events_source_event",
            "source_event_id",
            postgresql_where=sa.text("source_event_id IS NOT NULL"),
        ),
    )


class GoalContinuation(Base):
    """Durable goal wait."""

    __tablename__ = "goal_continuations"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    goal_id: Mapped[str] = mapped_column(String(255), ForeignKey("goal_runs.id", ondelete="CASCADE"), nullable=False)
    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    goal_version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="active")
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    workflow_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    workflow_run_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    wait_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    expected_fire_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    health_check_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expected_event: Mapped[Any] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb")
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    extra_metadata: Mapped[Any] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    goal = orm_relationship("GoalRun", back_populates="continuations")
    conversation = orm_relationship("Conversation", back_populates="goal_continuations")

    __table_args__ = (
        CheckConstraint("goal_version >= 1", name="check_goal_continuations_goal_version_positive"),
        CheckConstraint(
            f"status IN ({_sql_string_values(GOAL_CONTINUATION_STATUS_VALUES)})",
            name="check_goal_continuations_status",
        ),
        CheckConstraint("btrim(summary) <> ''", name="check_goal_continuations_summary_nonempty"),
        CheckConstraint(
            f"wait_kind IS NULL OR wait_kind IN ({_sql_string_values(GOAL_CONTINUATION_WAIT_KIND_VALUES)})",
            name="check_goal_continuations_wait_kind",
        ),
        CheckConstraint("jsonb_typeof(expected_event) = 'object'", name="check_goal_continuations_event_object"),
        CheckConstraint("jsonb_typeof(extra_metadata) = 'object'", name="check_goal_continuations_metadata_object"),
        Index("idx_goal_continuations_goal", "goal_id"),
        Index("idx_goal_continuations_conversation_status", "conversation_id", "status", "updated_at"),
        Index(
            "idx_goal_continuations_active_health",
            "health_check_at",
            "created_at",
            # allow[QRY-5/formatted-sql:module-constant]: goal status tuples are literal module constants
            postgresql_where=sa.text(f"status IN ({_sql_string_values(GOAL_ACTIVE_CONTINUATION_STATUS_VALUES)})"),
        ),
        Index(
            "uq_goal_continuations_goal_idempotency_key",
            "goal_id",
            "idempotency_key",
            unique=True,
            postgresql_where=sa.text("idempotency_key IS NOT NULL"),
        ),
        Index(
            "idx_goal_continuations_workflow_run",
            "workflow_run_id",
            postgresql_where=sa.text("workflow_run_id IS NOT NULL"),
        ),
    )


class ConversationMaintenanceEpoch(Base):
    __tablename__ = "conversation_maintenance_epoch"
    singleton: Mapped[bool] = mapped_column(Boolean, primary_key=True, server_default=sa.true())
    eligible_since: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=sa.text("(clock_timestamp() AT TIME ZONE 'UTC'::text)")
    )
    __table_args__ = (CheckConstraint("singleton", name="maintenance_epoch_singleton_check"),)


class ConversationMaintenanceProgress(Base):
    __tablename__ = "conversation_maintenance_progress"
    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    operation: Mapped[str] = mapped_column(Text, primary_key=True)
    completed_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("'-1'::integer"))
    claim_token: Mapped[uuid.UUID | None] = mapped_column(postgresql.UUID(as_uuid=True))
    claimed_through_seq: Mapped[int | None] = mapped_column(BigInteger)
    claim_scope_partition_key: Mapped[str | None] = mapped_column(Text)
    runtime_scope_snapshot: Mapped[Any | None] = mapped_column(postgresql.JSONB())
    runtime_scope_snapshot_recorded: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.false())
    review_digest: Mapped[str | None] = mapped_column(String(64))
    application_outcome: Mapped[str | None] = mapped_column(Text)
    last_outcome: Mapped[str | None] = mapped_column(Text)
    failure_streak: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sa.text("0"))
    retry_not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reconcile_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sa.text("0"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    __table_args__ = (
        CheckConstraint("operation IN ('memory', 'wiki')", name="maintenance_operation_check"),
        CheckConstraint("completed_seq >= -1", name="maintenance_completed_seq_check"),
        CheckConstraint("(claim_token IS NULL) = (claimed_through_seq IS NULL)", name="maintenance_claim_pair_check"),
        CheckConstraint(
            "claim_token IS NOT NULL OR claim_scope_partition_key IS NULL",
            name="maintenance_claim_scope_check",
        ),
        CheckConstraint(
            "claimed_through_seq IS NULL OR claimed_through_seq > completed_seq", name="maintenance_claim_range_check"
        ),
        CheckConstraint("failure_streak >= 0 AND reconcile_attempts >= 0", name="maintenance_retry_counter_check"),
        CheckConstraint(
            "application_outcome IS NULL OR claim_token IS NOT NULL", name="maintenance_application_claim_check"
        ),
        Index(
            "maintenance_parked_claim_idx",
            "reconcile_attempts",
            "updated_at",
            "conversation_id",
            "operation",
            postgresql_where=sa.text("claim_token IS NOT NULL"),
        ),
        Index(
            "maintenance_failure_streak_idx",
            "failure_streak",
            postgresql_where=sa.text("failure_streak > 0"),
        ),
    )


class ConversationGrant(Base):
    """Generic conversation access grants."""

    __tablename__ = "conversation_grants"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    grantee_type: Mapped[ConversationGrantGranteeType] = mapped_column(String(32), nullable=False)
    grantee_id: Mapped[str] = mapped_column(String(255), nullable=False)
    access_level: Mapped[ConversationGrantAccessLevel] = mapped_column(String(32), nullable=False)
    grant_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    granted_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    conversation = orm_relationship("Conversation", back_populates="conversation_grants")

    __table_args__ = (
        CheckConstraint("grantee_type IN ('user', 'tenant')", name="check_conversation_grant_grantee_type"),
        CheckConstraint("access_level IN ('owner', 'editor', 'viewer')", name="check_conversation_grant_access_level"),
        CheckConstraint(
            "grantee_type != 'tenant' OR (grantee_id = '*' AND access_level = 'viewer')",
            name="check_conversation_grant_tenant_viewer",
        ),
        CheckConstraint(
            "access_level != 'owner' OR (grantee_type = 'user' AND grant_source = 'owner')",
            name="check_conversation_grant_owner_source",
        ),
        Index(
            "uq_conversation_grants_active_grantee",
            "conversation_id",
            "grantee_type",
            "grantee_id",
            unique=True,
            postgresql_where=sa.text("revoked_at IS NULL"),
        ),
        Index("idx_conversation_grants_grantee", "grantee_type", "grantee_id", "access_level"),
        Index("idx_conversation_grants_conversation", "conversation_id"),
    )


class ConversationUserState(Base):
    """Per-user conversation state such as read cursors."""

    __tablename__ = "conversation_user_state"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    last_read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )

    conversation = orm_relationship("Conversation", back_populates="conversation_user_states")

    __table_args__ = (
        Index("uq_conversation_user_state_user", "conversation_id", "user_id", unique=True),
        Index("idx_conversation_user_state_user_read", "user_id", "last_read_at"),
    )


class ConversationSystemPrompt(Base):
    """The exact system message one agent scope of a conversation sends to the model.

    Rendered on the scope's first request and reused byte-for-byte for every later
    request, so the provider prompt-cache prefix never changes mid-conversation.
    ``scope_key`` identifies the root agent or a sub-agent scope.
    """

    __tablename__ = "conversation_system_prompts"

    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    scope_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    # The scope's acting user, agent (``system_prompt_agent_key``) and whether it is a sub-agent scope: a root run
    # without the chat request's scope (wakes, follow-ups) sends the newest root prompt of its user and agent.
    user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    agent_key: Mapped[str] = mapped_column(Text, nullable=False)
    delegated: Mapped[bool] = mapped_column(Boolean, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    cache_breakpoint_offsets: Mapped[Any] = mapped_column(JSONB, nullable=False)
    # Names of the runtime prompt blocks rendered into ``content``, reported as the blocks each request sends.
    block_names: Mapped[Any] = mapped_column(JSONB, nullable=False)
    provenance: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    __table_args__ = (
        Index(
            "idx_conversation_system_prompts_latest_root",
            "conversation_id",
            "user_id",
            "agent_key",
            "created_at",
            postgresql_where=sa.text("NOT delegated"),
        ),
    )


# These receipt tables use bound SQL at runtime. Declare their physical contract for schema comparison.
sa.Table(
    "conversation_system_prompt_uses",
    Base.metadata,
    Column("conversation_id", String(255), primary_key=True),
    Column("call_id", String(255), primary_key=True),
    Column("message_id", String(255), nullable=False),
    Column("scope_key", String(64), nullable=False),
    Column("agent_id", String(255), nullable=False),
    Column("user_id", String(255), nullable=False),
    ForeignKeyConstraint(
        ["conversation_id", "scope_key"],
        ["conversation_system_prompts.conversation_id", "conversation_system_prompts.scope_key"],
        ondelete="CASCADE",
    ),
)

sa.Table(
    "conversation_run_callbacks",
    Base.metadata,
    Column("run_id", String(255), ForeignKey("conversation_runs.id", ondelete="CASCADE"), primary_key=True),
    Column("callback_url", Text, nullable=False),
    Column("secret_enc", Text, nullable=False),
    Column("outbox_id", postgresql.UUID, unique=True),
    Column("created_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
    CheckConstraint("length(callback_url)>0", name="conversation_run_callbacks_callback_url_check"),
    CheckConstraint("length(secret_enc)>0", name="conversation_run_callbacks_secret_enc_check"),
)

sa.Table(
    "tool_operation_receipts",
    Base.metadata,
    Column("idempotency_key", String(64), primary_key=True),
    Column("intent_digest", String(64), nullable=False),
    Column("attempt_id", postgresql.UUID, nullable=False, unique=True),
    Column("status", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    CheckConstraint("(status = 'started') = (finished_at IS NULL)", name="tool_operation_receipts_check"),
    CheckConstraint("status IN ('started','completed','unknown')", name="tool_operation_receipts_status_check"),
)

sa.Table(
    "llm_parameter_receipts",
    Base.metadata,
    Column("usage_event_key", Text, primary_key=True),
    Column("conversation_id", String(255), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False),
    Column("call_id", Text, nullable=False),
    Column("model_id", String(255), nullable=False),
    Column("saved_agent_id", String(255)),
    Column("saved_agent_revision", Integer),
    CheckConstraint(
        "(saved_agent_id IS NULL) = (saved_agent_revision IS NULL) "
        "AND (saved_agent_id IS NULL OR length(saved_agent_id)>0) AND saved_agent_revision>0",
        name="llm_parameter_receipts_saved_definition_check",
    ),
    Column("created_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
    Column("temperature", sa.Double),
    Column("max_tokens", Integer),
    Column("top_p", sa.Double),
    Column("frequency_penalty", sa.Double),
    Column("presence_penalty", sa.Double),
    Column("response_format_type", String(16)),
    Column("response_format_sha256", sa.CHAR(64)),
    CheckConstraint(
        "(response_format_type IS NULL) = (response_format_sha256 IS NULL)", name="llm_parameter_receipts_check"
    ),
    Index("llm_parameter_receipts_conversation_call", "conversation_id", "call_id"),
    CheckConstraint("temperature BETWEEN 0 AND 2", name="llm_parameter_receipts_temperature_check"),
    CheckConstraint("max_tokens > 0", name="llm_parameter_receipts_max_tokens_check"),
    CheckConstraint("top_p BETWEEN 0 AND 1", name="llm_parameter_receipts_top_p_check"),
    CheckConstraint("frequency_penalty BETWEEN -2 AND 2", name="llm_parameter_receipts_frequency_penalty_check"),
    CheckConstraint("presence_penalty BETWEEN -2 AND 2", name="llm_parameter_receipts_presence_penalty_check"),
    CheckConstraint(
        "response_format_type IN ('text','json_object','json_schema')",
        name="llm_parameter_receipts_response_format_type_check",
    ),
)


class ConversationCitationHandle(Base):
    """A short citation handle (``c<ordinal>``) the server assigned to one source in a conversation.

    The model cites ``<cite ref="c3"/>``; egress expands it from ``citation``,
    the canonical attributes of the source. A source keeps its handle for the
    life of the conversation, and delegated sub-agents share the root
    conversation's handles.
    """

    __tablename__ = "conversation_citation_handles"

    conversation_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    citation_type: Mapped[str] = mapped_column(String(16), nullable=False)
    source_identity: Mapped[str] = mapped_column(Text, nullable=False)
    source_identity_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    citation: Mapped[Any] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint("ordinal BETWEEN 1 AND 999999999", name="check_conversation_citation_handles_ordinal_positive"),
        CheckConstraint(
            "citation_type IN ('kb', 'web', 'file', 'kb_document', 'wiki')",
            name="check_conversation_citation_handles_citation_type",
        ),
        CheckConstraint(
            "jsonb_typeof(citation) = 'object'",
            name="check_conversation_citation_handles_citation_object",
        ),
        CheckConstraint(
            "source_identity_digest ~ '^[0-9a-f]{64}$'",
            name="check_conversation_citation_handles_digest",
        ),
        UniqueConstraint(
            "conversation_id",
            "citation_type",
            "source_identity_digest",
            name="uq_conversation_citation_handles_source",
        ),
    )


class ConversationContextRef(Base):
    """Generic external refs associated with a conversation."""

    __tablename__ = "conversation_context_refs"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    ref_system: Mapped[str] = mapped_column(String(64), nullable=False)
    ref_type: Mapped[str] = mapped_column(String(64), nullable=False)
    ref_id: Mapped[str] = mapped_column(String(255), nullable=False)
    relationship: Mapped[str] = mapped_column(String(64), nullable=False, server_default="related")
    label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    extra_metadata: Mapped[Any] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )

    conversation = orm_relationship("Conversation", back_populates="conversation_context_refs")

    __table_args__ = (
        CheckConstraint(
            "jsonb_typeof(extra_metadata) = 'object'",
            name="check_conversation_context_refs_extra_metadata_object",
        ),
        Index(
            "uq_conversation_context_refs_ref",
            "conversation_id",
            "ref_system",
            "ref_type",
            "ref_id",
            "relationship",
            unique=True,
        ),
        Index("idx_conversation_context_refs_lookup", "ref_system", "ref_type", "ref_id"),
        Index("idx_conversation_context_refs_conversation", "conversation_id"),
    )


class SlackBot(Base):
    """One tenant-owned Slack application bound to an ordinary agent."""

    __tablename__ = "slack_bots"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(255), ForeignKey("agents.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    commands: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    bot_scopes: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    encrypted_credentials: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    credentials_metadata: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("true"))
    last_tested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_test_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        Index(
            "uq_slack_bots_client",
            sa.text("((credentials_metadata -> 'client_id'::text) ->> 'fingerprint'::text)"),
            unique=True,
        ),
    )


class SlackInstallation(Base):
    """Slack workspace installation and encrypted OAuth tokens."""

    __tablename__ = "slack_installations"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
    )
    bot_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("slack_bots.id"), nullable=False
    )
    slack_team_id: Mapped[str] = mapped_column(String(64), nullable=False)
    slack_team_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    slack_enterprise_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    slack_enterprise_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    app_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    bot_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    installed_by_slack_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    installed_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    encrypted_bot_token: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_user_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    bot_token_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    bot_token_last_four: Mapped[str | None] = mapped_column(String(16), nullable=True)
    user_token_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_token_last_four: Mapped[str | None] = mapped_column(String(16), nullable=True)
    bot_scopes: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    user_scopes: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    incoming_webhook: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    response_metadata: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("true"))
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    @classmethod
    def live(cls) -> sa.ColumnElement[bool]:
        """The one liveness predicate: an installation is live until disabled (``is_enabled`` mirrors it)."""
        return cls.disabled_at.is_(None)

    __table_args__ = (
        CheckConstraint("is_enabled = (disabled_at IS NULL)", name="ck_slack_installations_enabled_not_disabled"),
        Index("uq_slack_installations_bot_team", "bot_id", "slack_team_id", unique=True),
        Index("idx_slack_installations_enabled", "is_enabled"),
    )


class SlackWorkspaceAccess(Base):
    """Tenant-admin authorization shared by every bot installed in one workspace."""

    __tablename__ = "slack_workspace_access"
    slack_team_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.false())
    updated_by_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class SlackOAuthState(Base):
    """Short-lived Slack OAuth CSRF state bound to a tenant admin install flow."""

    __tablename__ = "slack_oauth_states"
    __mapper_args__ = {"eager_defaults": True}

    state: Mapped[str] = mapped_column(String(512), primary_key=True)
    bot_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("slack_bots.id"), nullable=False
    )
    tenant_id: Mapped[str] = mapped_column(String(255), nullable=False)
    admin_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    redirect_uri: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (Index("idx_slack_oauth_states_expires", "expires_at"),)


class SlackUserLink(Base):
    """Link between raw Slack identity keys and one canonical AgentFlow principal."""

    __tablename__ = "slack_user_links"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
    )
    slack_team_id: Mapped[str] = mapped_column(String(64), nullable=False)
    slack_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    principal_id: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    linked_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        Index(
            "uq_slack_user_links_active_user",
            "slack_team_id",
            "slack_user_id",
            unique=True,
            postgresql_where=sa.text("is_active"),
        ),
        sa.CheckConstraint(
            "principal_id = btrim(principal_id) AND principal_id LIKE 'afp:v1:human:%'",
            name="ck_slack_user_links_human_principal",
        ),
        Index("idx_slack_user_links_principal", "principal_id"),
        Index(
            "uq_slack_user_links_active_principal",
            "slack_team_id",
            "principal_id",
            unique=True,
            postgresql_where=sa.text("is_active"),
        ),
        Index("idx_slack_user_links_email", "slack_team_id", "email"),
    )


class SlackUserLinkOAuthState(Base):
    """Short-lived hashed state for a human Slack OIDC self-link flow."""

    __tablename__ = "slack_user_link_oauth_states"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
    )
    state_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(255), nullable=False)
    principal_id: Mapped[str] = mapped_column(String(255), nullable=False)
    bot_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        ForeignKey("slack_bots.id", ondelete="CASCADE", name="fk_slack_user_link_state_bot"),
        nullable=False,
    )
    expected_slack_team_id: Mapped[str] = mapped_column(String(64), nullable=False)
    redirect_uri: Mapped[str] = mapped_column(String(2048), nullable=False)
    nonce_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    encrypted_code_verifier: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        sa.CheckConstraint(
            "state_hash = btrim(state_hash) AND length(state_hash) = 64",
            name="ck_slack_link_state_hash",
        ),
        sa.CheckConstraint(
            "tenant_id = btrim(tenant_id) AND tenant_id <> ''",
            name="ck_slack_link_state_tenant",
        ),
        sa.CheckConstraint(
            "principal_id = btrim(principal_id) AND principal_id LIKE 'afp:v1:human:%'",
            name="ck_slack_link_state_principal",
        ),
        sa.CheckConstraint(
            "expected_slack_team_id = btrim(expected_slack_team_id) AND expected_slack_team_id <> ''",
            name="ck_slack_link_state_team",
        ),
        sa.CheckConstraint(
            "redirect_uri = btrim(redirect_uri) AND redirect_uri <> ''",
            name="ck_slack_link_state_redirect",
        ),
        sa.CheckConstraint(
            "nonce_hash = btrim(nonce_hash) AND length(nonce_hash) = 64",
            name="ck_slack_link_nonce_hash",
        ),
        sa.UniqueConstraint("state_hash", name="uq_slack_user_link_oauth_state_hash"),
        Index("idx_slack_user_link_oauth_states_expires", "expires_at"),
    )


class SlackEventReceipt(Base):
    """Idempotency receipts for Slack Events API deliveries."""

    __tablename__ = "slack_event_receipts"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
    )
    bot_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("slack_bots.id"), nullable=False
    )
    slack_team_id: Mapped[str] = mapped_column(String(64), nullable=False)
    slack_event_id: Mapped[str] = mapped_column(String(255), nullable=False)
    slack_event_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    payload: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    processing_status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="received")
    error_info: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "processing_status IN ('received', 'processing', 'processed', 'failed', 'ignored')",
            name="check_slack_event_receipt_status",
        ),
        Index("uq_slack_event_receipts_event", "bot_id", "slack_team_id", "slack_event_id", unique=True),
        Index("idx_slack_event_receipts_status", "processing_status", "received_at"),
    )


class SlackThreadBinding(Base):
    """Mapping from a Slack thread to the AgentFlow conversation that owns it."""

    __tablename__ = "slack_thread_bindings"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
    )
    bot_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("slack_bots.id"), nullable=False
    )
    slack_team_id: Mapped[str] = mapped_column(String(64), nullable=False)
    slack_channel_id: Mapped[str] = mapped_column(String(64), nullable=False)
    slack_thread_ts: Mapped[str] = mapped_column(String(64), nullable=False)
    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    created_by_slack_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_slack_message_ts: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_agent_message_ts: Mapped[str | None] = mapped_column(String(64), nullable=True)
    extra_metadata: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    conversation = orm_relationship("Conversation")

    __table_args__ = (
        Index(
            "uq_slack_thread_bindings_active_thread",
            "bot_id",
            "slack_team_id",
            "slack_channel_id",
            "slack_thread_ts",
            unique=True,
            postgresql_where=sa.text("archived_at IS NULL"),
        ),
        Index(
            "uq_slack_thread_bindings_active_conversation",
            "conversation_id",
            unique=True,
            postgresql_where=sa.text("archived_at IS NULL"),
        ),
        Index("idx_slack_thread_bindings_conversation", "conversation_id"),
    )


class TeamsBot(Base):
    __tablename__ = "teams_bots"

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(255), ForeignKey("agents.id"), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    microsoft_tenant_id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), nullable=False)
    client_id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), nullable=False, unique=True)
    encrypted_client_secret: Mapped[str] = mapped_column(Text, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("true"))
    thread_replies_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("true"))


class TeamsThread(Base):
    __tablename__ = "teams_threads"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    bot_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("teams_bots.id", ondelete="CASCADE"), nullable=False
    )
    active_job_id: Mapped[str | None] = mapped_column(String(255), nullable=True)


class TeamsUserLink(Base):
    __tablename__ = "teams_user_links"

    bot_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("teams_bots.id", ondelete="CASCADE"), primary_key=True
    )
    principal_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    microsoft_user_id: Mapped[uuid.UUID | None] = mapped_column(postgresql.UUID(as_uuid=True), nullable=True)
    __table_args__ = (
        UniqueConstraint("bot_id", "email", name="uq_teams_user_link_email"),
        UniqueConstraint("bot_id", "microsoft_user_id", name="uq_teams_user_link_microsoft_user"),
    )


class ConversationRootTurnLease(Base):
    """Tenant-local authority for protected root-turn transactions."""

    __tablename__ = "conversation_root_turn_leases"

    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    owner_id: Mapped[uuid.UUID | None] = mapped_column(postgresql.UUID(as_uuid=True), nullable=True)
    attempt_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("generation >= 0", name="check_root_turn_generation_nonnegative"),
        CheckConstraint(
            "(owner_id IS NULL AND attempt_id IS NULL AND expires_at IS NULL) OR "
            "(owner_id IS NOT NULL AND attempt_id IS NOT NULL AND expires_at IS NOT NULL AND generation >= 1)",
            name="check_root_turn_owner_complete",
        ),
        CheckConstraint("attempt_id IS NULL OR btrim(attempt_id) <> ''", name="check_root_turn_attempt_nonempty"),
    )


class NonblockingQuestion(Base):
    """A root-agent ``ask_question`` request and its answer.

    The asking tool call completes immediately, so the answer can arrive after
    the turn ended or after a restart. The row is addressable by the wire
    request id alone and owns the single pending -> answered transition.
    ``delivered_root_call_id`` records the running root turn that received the
    answer mid-turn, so the after-turn follow-up does not answer it twice.
    """

    __tablename__ = "nonblocking_questions"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    call_id: Mapped[str] = mapped_column(String(255), nullable=False)
    root_call_id: Mapped[str] = mapped_column(String(255), nullable=False)
    questions: Mapped[Any] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    answers: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    responder: Mapped[str | None] = mapped_column(String(255), nullable=True)
    answer_part_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    delivered_root_call_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    answered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        CheckConstraint("status IN ('pending', 'answered')", name="check_nonblocking_question_status"),
        CheckConstraint("jsonb_typeof(questions) = 'array'", name="check_nonblocking_question_questions_array"),
        CheckConstraint(
            "(status = 'pending' AND answers IS NULL AND responder IS NULL AND answer_part_id IS NULL "
            "AND answered_at IS NULL AND delivered_root_call_id IS NULL) OR "
            "(status = 'answered' AND jsonb_typeof(answers) = 'object' AND responder IS NOT NULL "
            "AND answer_part_id IS NOT NULL AND answered_at IS NOT NULL)",
            name="check_nonblocking_question_answer_complete",
        ),
        Index("idx_nonblocking_questions_conversation", "conversation_id"),
        Index("idx_nonblocking_questions_answer_part", "answer_part_id", unique=True),
    )


class ClientRequestCancellationFence(Base):
    """Durable Stop for explicit actor/tenant/partition client-correlation scope."""

    __tablename__ = "client_request_cancellation_fences"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(255), nullable=False)
    user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    scope_partition_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    client_call_id: Mapped[str] = mapped_column(String(255), nullable=False)
    authorization_scope_key: Mapped[str] = mapped_column(String(96), nullable=False)
    authorization_scope_path: Mapped[Any] = mapped_column(JSONB, nullable=False)
    stop_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stop_requested_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    stop_authority: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "tenant_id <> '' AND tenant_id = btrim(tenant_id) "
            "AND user_id <> '' AND user_id = btrim(user_id) "
            "AND client_call_id <> '' AND client_call_id = btrim(client_call_id) "
            "AND (scope_partition_key IS NULL "
            "OR (scope_partition_key <> '' AND scope_partition_key = btrim(scope_partition_key)))",
            name="ck_client_request_fence_exact_scope",
        ),
        CheckConstraint(
            "authorization_scope_key <> '' AND authorization_scope_key = btrim(authorization_scope_key) "
            "AND jsonb_typeof(authorization_scope_path) = 'array'",
            name="ck_client_request_fence_authorization_scope",
        ),
        CheckConstraint(
            "(stop_requested_at IS NULL AND stop_requested_by_user_id IS NULL AND stop_authority IS NULL) OR "
            "(stop_requested_at IS NOT NULL AND stop_requested_by_user_id IS NOT NULL "
            "AND stop_authority IN ('owner', 'tenant_admin') "
            "AND (stop_authority = 'tenant_admin' OR stop_requested_by_user_id = user_id))",
            name="ck_client_request_fence_stop_authority",
        ),
        Index(
            "uq_client_request_cancellation_scope",
            "tenant_id",
            "user_id",
            sa.text("COALESCE(scope_partition_key, '')"),
            "authorization_scope_key",
            "client_call_id",
            unique=True,
        ),
    )


class ClientRequestExecutionAdmission(Base):
    """Actual root coordinates; producer cleanup and fenced recovery are distinct evidence."""

    __tablename__ = "client_request_execution_admissions"

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(), primary_key=True, server_default=sa.text("gen_random_uuid()"))
    fence_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("client_request_cancellation_fences.id"), nullable=False
    )
    conversation_id: Mapped[str] = mapped_column(String(255), nullable=False)
    root_call_id: Mapped[str] = mapped_column(String(255), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    execution_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    drained_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    producer_recovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stop_job_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    stop_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        sa.UniqueConstraint("fence_id", "root_call_id", name="uq_client_request_admission_root"),
        CheckConstraint(
            "conversation_id <> '' AND conversation_id = btrim(conversation_id) "
            "AND root_call_id <> '' AND root_call_id = btrim(root_call_id) "
            "AND agent_id <> '' AND agent_id = btrim(agent_id)",
            name="ck_client_request_admission_exact_coordinates",
        ),
        CheckConstraint(
            "stop_confirmed_at IS NULL OR "
            "((drained_at IS NOT NULL OR producer_recovered_at IS NOT NULL) "
            "AND (execution_started_at IS NULL OR stop_job_id IS NOT NULL))",
            name="ck_client_request_admission_stop_proof",
        ),
        Index(
            "idx_client_request_admissions_pending_stop",
            "fence_id",
            "created_at",
            "id",
            postgresql_where=sa.text("stop_confirmed_at IS NULL"),
        ),
    )


class ConversationRun(Base):
    """Root execution lifecycle for a conversation turn."""

    __tablename__ = "conversation_runs"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    root_call_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    root_turn_generation: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    admission_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(
        String(50), default="running", nullable=False, server_default=sa.text("'running'::character varying")
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    error_info: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    extra_metadata: Mapped[Any] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb")
    )

    conversation = orm_relationship("Conversation", back_populates="conversation_runs")

    __table_args__ = (
        CheckConstraint(
            "root_turn_generation IS NULL OR root_turn_generation >= 1",
            name="check_conversation_run_root_turn_generation",
        ),
        CheckConstraint(
            "jsonb_typeof(extra_metadata) = 'object'",
            name="check_conversation_runs_extra_metadata_object",
        ),
        CheckConstraint(
            "status IN ('queued', 'running', 'waiting_for_user', 'completed', 'failed', 'cancelled')",
            name="check_conversation_run_status",
        ),
        Index("idx_conversation_runs_conversation_status", "conversation_id", "status"),
        Index("idx_conversation_runs_user_status", "user_id", "status"),
        Index("idx_conversation_runs_updated_at", "updated_at"),
        Index(
            "idx_conversation_runs_recovery_updated", "conversation_id", sa.text("updated_at DESC"), sa.text("id DESC")
        ),
        Index(
            "idx_conversation_runs_latest",
            "conversation_id",
            sa.text("started_at DESC"),
            sa.text("id DESC"),
            postgresql_include=["status"],
        ),
        Index(
            "idx_conversation_runs_active_cursor",
            "conversation_id",
            postgresql_where=sa.text("status IN ('queued', 'running')"),
        ),
        Index(
            "uq_conversation_runs_root_call_id",
            "root_call_id",
            unique=True,
            postgresql_where=sa.text("root_call_id IS NOT NULL"),
        ),
        Index(
            "uq_conversation_runs_open_message",
            "conversation_id",
            "message_id",
            unique=True,
            postgresql_where=sa.text("message_id IS NOT NULL AND status IN ('queued', 'running', 'waiting_for_user')"),
        ),
    )


class ConversationMarker(Base):
    """Filterable inbox/action marker for a conversation."""

    __tablename__ = "conversation_markers"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(
        String(32), default="active", nullable=False, server_default=sa.text("'active'::character varying")
    )
    source_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    value: Mapped[Any] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    conversation = orm_relationship("Conversation", back_populates="conversation_markers")

    __table_args__ = (
        CheckConstraint("jsonb_typeof(value) = 'object'", name="check_conversation_markers_value_object"),
        CheckConstraint(
            "kind IN ('needs_approval', 'needs_reply', 'needs_review')",
            name="check_conversation_marker_kind",
        ),
        CheckConstraint("state IN ('active', 'resolved')", name="check_conversation_marker_state"),
        CheckConstraint(
            "source_type IS NULL OR source_type IN ('approval_request', 'question_request', 'artifact', 'goal')",
            name="check_conversation_marker_source_type",
        ),
        Index("idx_conversation_markers_conversation_kind_state", "conversation_id", "kind", "state"),
        Index("idx_conversation_markers_user_kind_state", "user_id", "kind", "state"),
        Index(
            "idx_conversation_markers_source",
            "source_type",
            "source_id",
            postgresql_where=sa.text("source_id IS NOT NULL"),
        ),
        Index(
            "idx_conversation_markers_active_conversation",
            "conversation_id",
            "updated_at",
            postgresql_where=sa.text("state = 'active'"),
        ),
    )


class ExecutionMetric(Base):
    """Execution metrics table storing performance and LLM usage data."""

    __tablename__ = "execution_metrics"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[str] = mapped_column(String(255), primary_key=True, default=lambda: str(uuid.uuid4()))
    call_id: Mapped[str] = mapped_column(
        String(255),
        nullable=False,  # Logical join to conversation_parts.call_id (FK dropped in migration 005)
    )
    # Nulled (not deleted) when the owning conversation is deleted so cost /
    # token-spend audit rows survive — see the FK ``ondelete=SET NULL``.
    conversation_id: Mapped[str | None] = mapped_column(
        String(255),
        ForeignKey("conversations.id", ondelete="SET NULL"),
        nullable=True,
    )
    execution_type: Mapped[str] = mapped_column(String(50), nullable=False)

    # Token and cost metrics
    total_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=sa.text("0"))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=sa.text("0"))
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=sa.text("0"))
    total_cost: Mapped[float] = mapped_column(
        Float, default=0.0, nullable=False, server_default=sa.text("'0'::double precision")
    )
    llm_calls: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=sa.text("0"))
    models_used: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True))  # List of model names used

    # Performance metrics
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    success: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=sa.true())
    error_type: Mapped[str | None] = mapped_column(String(255))
    error_message: Mapped[str | None] = mapped_column(Text)

    # Custom metrics
    custom_metrics: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True))
    timestamp: Mapped[datetime] = mapped_column(DateTime, default=func.now(), nullable=False, server_default=func.now())

    # Relationships
    conversation = orm_relationship("Conversation", back_populates="execution_metrics")

    # Constraints and indexes
    __table_args__ = (
        CheckConstraint("total_tokens >= 0", name="check_total_tokens_positive"),
        CheckConstraint("input_tokens >= 0", name="check_input_tokens_positive"),
        CheckConstraint("output_tokens >= 0", name="check_output_tokens_positive"),
        CheckConstraint("total_cost >= 0", name="check_total_cost_positive"),
        CheckConstraint("llm_calls >= 0", name="check_llm_calls_positive"),
        CheckConstraint("duration_ms >= 0", name="check_metric_duration_positive"),
        CheckConstraint(
            "models_used IS NULL OR jsonb_typeof(models_used) = 'array'",
            name="ck_execution_metrics_models_used_jsonb_type",
        ),
        CheckConstraint(
            "custom_metrics IS NULL OR jsonb_typeof(custom_metrics) = 'object'",
            name="ck_execution_metrics_custom_metrics_jsonb_type",
        ),
        Index("idx_execution_metrics_conversation_id", "conversation_id"),
        Index("idx_execution_metrics_call_id", "call_id"),
        Index("idx_execution_metrics_execution_type", "execution_type"),
        Index("idx_execution_metrics_timestamp", "timestamp"),
        Index("idx_execution_metrics_timestamp_type", "timestamp", "execution_type"),
        Index("idx_execution_metrics_success", "success"),
    )


class ConversationRecoveryChange(Base):
    """Latest row identity changes; deleted identities live until conversation deletion."""

    __tablename__ = "conversation_recovery_changes"
    __table_args__ = (
        CheckConstraint("entity_kind IN ('part', 'metric', 'run', 'artifact')", name="ck_recovery_change_kind"),
        CheckConstraint("writer_xid BETWEEN 0 AND 18446744073709551615", name="ck_recovery_change_xid"),
        Index("ix_recovery_changes_writer", "conversation_id", "writer_xid", "entity_kind", "entity_id"),
    )
    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    entity_kind: Mapped[str] = mapped_column(String(10), primary_key=True)
    entity_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    writer_xid: Mapped[Decimal] = mapped_column(sa.Numeric(20, 0), nullable=False)


class ConversationPart(Base):
    """Unified conversation parts table.

    Every conversation element (user messages, agent text segments, tool /
    sub-agent executions) is a row ordered by seq, with ``parent_call_id``
    creating the nesting tree.
    """

    __tablename__ = "conversation_parts"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    part_type: Mapped[str] = mapped_column(String(50), nullable=False)
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False)

    content: Mapped[str | None] = mapped_column(Text)  # Transcript text only (user/system/agent)
    # content may be NULL for tool/system parts; coalesce keeps the generated
    # column total so the GIN index covers every row.
    content_tsvector: Mapped[Any | None] = mapped_column(
        TSVECTOR, sa.Computed("to_tsvector('english', coalesce(content, ''))", persisted=True), deferred=True
    )
    enrichment_data: Mapped[Any | None] = mapped_column(JSONB)  # User-turn enrichment and hidden replay input

    call_id: Mapped[str | None] = mapped_column(String(255))  # Execution ID (NULL for user/system)
    parent_call_id: Mapped[str | None] = mapped_column(String(255))  # Nesting scope (NULL for root-level)
    root_call_id: Mapped[str | None] = mapped_column(String(255))  # Root execution of the turn

    tool_name: Mapped[str | None] = mapped_column(String(255))  # Tool/sub-agent name
    input_data: Mapped[Any | None] = mapped_column(JSONB)
    output_data: Mapped[Any | None] = mapped_column(JSONB)
    error_info: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True))
    status: Mapped[str | None] = mapped_column(
        String(50)
    )  # queued, running, completed, failed, cancelled (NULL for user/system/agent text)

    started_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=sa.text("(clock_timestamp() AT TIME ZONE 'UTC'::text)"), nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    duration_ms: Mapped[int | None] = mapped_column(Integer)

    # Soft-replace marker for parts superseded by a regenerate. Active-view
    # readers filter ``replaced_at IS NULL``; cost / metric / outbox paths
    # remain unfiltered so token spend and tool completions survive.
    replaced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    display_metadata: Mapped[Any] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb")
    )
    extra_metadata: Mapped[Any] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb")
    )
    feedback: Mapped[str | None] = mapped_column(String(32))  # Assistant message feedback: thumbs_up / thumbs_down
    feedback_updated_at: Mapped[datetime | None] = mapped_column(DateTime)

    # Relationships
    conversation = orm_relationship("Conversation", back_populates="conversation_parts")

    # Constraints and indexes
    __table_args__ = (
        CheckConstraint(
            "jsonb_typeof(display_metadata) = 'object'",
            name="check_conversation_parts_display_metadata_object",
        ),
        CheckConstraint(
            "jsonb_typeof(extra_metadata) = 'object'",
            name="check_conversation_parts_extra_metadata_object",
        ),
        CheckConstraint(
            "part_type IN ("
            "'user', "
            "'agent_text', "
            "'agent_reasoning', "
            "'tool_request', "
            "'tool_response', "
            "'sub_agent_request', "
            "'sub_agent_response', "
            "'phase_request', "
            "'phase_response', "
            "'system_event'"
            ")",
            name="check_part_type",
        ),
        CheckConstraint(
            "status IS NULL OR status IN ("
            "'queued', "
            "'running', "
            "'streaming', "
            "'pending_reflection', "
            "'completed', "
            "'failed', "
            "'cancelled', "
            "'failed_partial', "
            "'cancelled_partial'"
            ")",
            name="check_part_status",
        ),
        CheckConstraint(
            "feedback IS NULL OR (part_type = 'agent_text' AND feedback IN ('thumbs_up', 'thumbs_down'))",
            name="check_part_feedback",
        ),
        CheckConstraint("duration_ms IS NULL OR duration_ms >= 0", name="check_part_duration_positive"),
        Index("idx_cp_conversation_id", "conversation_id"),
        Index("idx_cp_conversation_seq", "conversation_id", "seq", unique=True),
        Index("idx_cp_parent_call_id", "parent_call_id"),
        Index("idx_cp_root_call_id", "root_call_id"),
        Index("idx_cp_call_id", "call_id"),
        Index("idx_cp_part_type", "part_type"),
        Index("idx_cp_tool_name", "tool_name"),
        Index("idx_cp_status", "status"),
        Index("idx_cp_started_at", "started_at"),
        Index("idx_cp_conversation_tool_type", "conversation_id", "tool_name", "part_type"),
        Index("idx_cp_unexecuted_response", "id", postgresql_where=sa.text("output_data->>'executed' = 'false'")),
        Index(
            "idx_cp_active_sub_agent_history",
            "conversation_id",
            "tool_name",
            "seq",
            postgresql_where=sa.text("replaced_at IS NULL AND part_type = 'sub_agent_request'"),
        ),
        Index(
            "idx_cp_active_parent_children_seq",
            "conversation_id",
            "parent_call_id",
            "seq",
            postgresql_where=sa.text("replaced_at IS NULL AND parent_call_id IS NOT NULL"),
        ),
        Index("idx_conversation_parts_fts", "content_tsvector", postgresql_using="gin"),
        Index(
            "idx_conversation_parts_cursor_feedback",
            "conversation_id",
            "feedback",
            postgresql_where=sa.text(
                "part_type = 'agent_text' AND replaced_at IS NULL AND parent_call_id IS NULL "
                "AND (status IS NULL OR status <> 'pending_reflection') "
                "AND NOT COALESCE(LOWER(TRIM(extra_metadata->>'ui_hidden')) IN ('true', '1', 'yes'), false) "
                "AND NOT COALESCE(LOWER(TRIM(extra_metadata->>'hidden')) IN ('true', '1', 'yes'), false) "
                "AND NOT COALESCE(LOWER(TRIM(extra_metadata->>'injected')) IN ('true', '1', 'yes'), false)"
            ),
        ),
    )


EXECUTION_KIND_KEY = "execution_kind"
ExecutionKind = Literal["foreground", "background"]
EXECUTION_KINDS: frozenset[str] = frozenset(get_args(ExecutionKind))


def foreground_run_filter():
    """Select an admitted human-requested root run that background turns must yield to."""
    return sa.and_(
        ConversationRun.status.in_(("queued", "running")),
        ConversationRun.extra_metadata[EXECUTION_KIND_KEY].astext == "foreground",
    )


def active_parts_filter():
    """Select published, non-replaced conversation parts.

    Use in every read path that reflects the user-visible conversation
    state. Drafts the retired reflection stage stored as ``pending_reflection``
    stay private. Cost / metric / outbox paths intentionally do NOT apply
    this filter so superseded and pending attempts remain auditable.
    """
    return sa.and_(
        ConversationPart.replaced_at.is_(None),
        sa.or_(ConversationPart.status.is_(None), ConversationPart.status != "pending_reflection"),
    )


_VISIBLE_MESSAGE_PART_TYPES = ("user", AGENT_TEXT_PART_TYPE)
_VISIBILITY_TRUTHY_VALUES_SQL = repr(VISIBILITY_TRUTHY_STRING_FLAG_VALUES)


def visible_message_flag_predicates() -> list[sa.TextClause]:
    """SQL predicates matching framework.database.base.is_user_visible_part flag decoding."""
    return [
        # allow[QRY-5/formatted-sql:module-constant]: flags and truthy values are framework.database.base literal tuples
        sa.text(
            f"NOT COALESCE(LOWER(TRIM(conversation_parts.extra_metadata->>'{flag}')) "
            f"IN {_VISIBILITY_TRUTHY_VALUES_SQL}, false)"
        )
        for flag in VISIBILITY_SUPPRESSING_FLAGS
    ]


def visible_message_flag_sql(table_alias: str) -> str:
    """Raw SQL predicates matching ``visible_message_flag_predicates``."""
    return "\n".join(
        f"AND NOT COALESCE(LOWER(TRIM({table_alias}.extra_metadata->>'{flag}')) "
        f"IN {_VISIBILITY_TRUTHY_VALUES_SQL}, false)"
        for flag in VISIBILITY_SUPPRESSING_FLAGS
    )


def visible_root_message_part_filter() -> tuple[sa.ColumnElement[bool] | sa.TextClause, ...]:
    """SQLAlchemy filters for active root user/assistant messages visible to users."""
    return (
        active_parts_filter(),
        ConversationPart.parent_call_id.is_(None),
        ConversationPart.part_type.in_(_VISIBLE_MESSAGE_PART_TYPES),
        *visible_message_flag_predicates(),
    )


def visible_root_message_sql(table_alias: str) -> str:
    """Raw SQL fragment for visible root user/assistant messages."""
    flag_predicates = visible_message_flag_sql(table_alias)
    return (
        f"{table_alias}.replaced_at IS NULL\n"
        f"AND {table_alias}.parent_call_id IS NULL\n"
        f"AND {table_alias}.part_type IN {_VISIBLE_MESSAGE_PART_TYPES!r}\n"
        f"{flag_predicates}"
    )


class Attachment(Base):
    """Attachment table storing file attachments linked to conversation parts."""

    __tablename__ = "attachments"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    conversation_id: Mapped[str | None] = mapped_column(
        String(255),
        ForeignKey("conversations.id", ondelete="SET NULL"),
        nullable=True,  # Nullable for universal uploads not tied to a conversation
    )
    part_id: Mapped[str | None] = mapped_column(
        String(255),
        ForeignKey("conversation_parts.id", ondelete="SET NULL"),
        nullable=True,  # Links attachment to a conversation_part (user part)
    )
    filename: Mapped[str] = mapped_column(String(500), nullable=False)
    file_type: Mapped[str] = mapped_column(String(50), nullable=False)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False)
    content_type: Mapped[str | None] = mapped_column(String(255))
    extra_metadata: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True))
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )

    # Relationships
    conversation = orm_relationship("Conversation", back_populates="attachments")

    # Constraints and indexes
    __table_args__ = (
        CheckConstraint("file_size >= 0", name="check_file_size_positive"),
        CheckConstraint(
            "extra_metadata IS NULL OR jsonb_typeof(extra_metadata) = 'object'",
            name="ck_attachments_extra_metadata_jsonb_type",
        ),
        Index("idx_attachments_conversation_id", "conversation_id"),
        Index("idx_attachments_part_id", "part_id"),
        Index("idx_attachments_file_type", "file_type"),
        Index("idx_attachments_uploaded_at", "uploaded_at"),
    )


_CATALOG_OWNER_SCOPE_CHECK = (
    "owner_scope IS NULL OR (jsonb_typeof(owner_scope) = 'object' "
    "AND owner_scope ?& ARRAY['provider', 'scope_type', 'scope_id'] "
    "AND owner_scope - 'provider' - 'scope_type' - 'scope_id' = '{}'::jsonb "
    "AND jsonb_typeof(owner_scope->'provider') = 'string' "
    "AND jsonb_typeof(owner_scope->'scope_type') = 'string' "
    "AND jsonb_typeof(owner_scope->'scope_id') = 'string' "
    "AND length(btrim(owner_scope->>'provider')) > 0 "
    "AND length(btrim(owner_scope->>'scope_type')) > 0 "
    "AND length(btrim(owner_scope->>'scope_id')) > 0 "
    "AND owner_scope->>'provider' = btrim(owner_scope->>'provider') "
    "AND owner_scope->>'scope_type' = btrim(owner_scope->>'scope_type') "
    "AND owner_scope->>'scope_id' = btrim(owner_scope->>'scope_id'))"
)


class SkillModel(Base):
    """Skill catalog row.

    Single source of truth for skills. Bootstrap upserts framework defaults
    into every tenant DB; tenants can add their own rows via the API.
    """

    __tablename__ = "skills"

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str] = mapped_column(String(1024), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    tags: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    required_tools: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    required_artifacts: Mapped[Any] = mapped_column(
        postgresql.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
    )
    required_skills: Mapped[Any] = mapped_column(
        postgresql.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
    )
    frontmatter: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    created_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    owner_scope: Mapped[Any | None] = mapped_column(postgresql.JSONB(none_as_null=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )
    revision: Mapped[int] = mapped_column(sa.Integer, nullable=False, server_default=sa.text("1"))
    available: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("true"))
    is_system_skill: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("false"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=sa.true())

    __table_args__ = (
        sa.CheckConstraint("jsonb_typeof(frontmatter) = 'object'", name="ck_skills_frontmatter_object"),
        sa.CheckConstraint(_CATALOG_OWNER_SCOPE_CHECK, name="ck_skills_owner_scope"),
        Index("idx_skills_active_name", "name", unique=True, postgresql_where=sa.text("is_active = true")),
        Index("idx_skills_tags", "tags", postgresql_using="gin"),
        Index("idx_skills_available_active", "available", "is_active"),
        Index("idx_skills_system_active", "is_system_skill", "is_active"),
        Index("idx_skills_is_active", "is_active"),
        Index("idx_skills_created_at", "created_at"),
        Index("idx_skills_created_by", "created_by_user_id"),
    )


class SkillDefinitionVersion(Base):
    """A superseded authored definition. Runtime grants and ownership always come from the live skill."""

    __tablename__ = "skill_definition_versions"

    skill_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("skills.id", ondelete="CASCADE"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    document: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False)
    superseded_by_user_id: Mapped[str | None] = mapped_column(String(255))
    superseded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (sa.CheckConstraint("revision > 0", name="ck_skill_definition_versions_revision"),)


class SkillFile(Base):
    """Support file inside a skill bundle."""

    __tablename__ = "skill_files"

    skill_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        ForeignKey("skills.id", ondelete="CASCADE"),
        primary_key=True,
    )
    path: Mapped[str] = mapped_column(String(500), primary_key=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    __table_args__ = (Index("idx_skill_files_skill", "skill_id"),)


class WikiPage(Base):
    """User-owned markdown page in the agent wiki memory surface."""

    __tablename__ = "wiki_pages"
    __mapper_args__ = {"eager_defaults": True}

    owner_user_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    scope_partition_key: Mapped[str] = mapped_column(
        Text,
        primary_key=True,
        default="wiki:unpartitioned:v1",
        nullable=False,
        server_default=sa.text("'wiki:unpartitioned:v1'::text"),
    )
    path: Mapped[str] = mapped_column(String(500), primary_key=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )


class WikiPageVersion(Base):
    """Prior content of a personal wiki page, recorded when it is deleted, replaced or edited.

    A side table rather than a soft-delete column: ``path`` is part of ``wiki_pages``' primary key, so a tombstoned
    row would block re-creating the page.
    """

    __tablename__ = "wiki_page_versions"

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    scope_partition_key: Mapped[str] = mapped_column(Text, nullable=False)
    path: Mapped[str] = mapped_column(String(500), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    op: Mapped[WikiPageVersionOp] = mapped_column(String(16), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    agent_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    __table_args__ = (
        CheckConstraint("op IN ('deleted', 'replaced', 'edited')", name="ck_wiki_page_versions_op"),
        Index(
            "idx_wiki_page_versions_owner_partition_recorded",
            "owner_user_id",
            "scope_partition_key",
            recorded_at.desc(),
        ),
        Index(
            "idx_wiki_page_versions_owner_partition_path_recorded",
            "owner_user_id",
            "scope_partition_key",
            "path",
            recorded_at.desc(),
        ),
    )


class ArtifactModel(Base):
    """Artifact catalog row (LLM-emitted artifact types).

    Distinct from ``ArtifactInstance`` (table ``artifact_instances``) which
    stores the runtime per-conversation artifact instances.
    """

    __tablename__ = "artifacts"

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    revision: Mapped[int] = mapped_column(sa.Integer, nullable=False, server_default="1")
    description: Mapped[str] = mapped_column(String(1024), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False, server_default="")  # the teaching prompt
    label: Mapped[str] = mapped_column(String(255), nullable=False)
    icon: Mapped[str] = mapped_column(String(100), nullable=False, server_default="sparkles")
    default_status: Mapped[str] = mapped_column(String(64), nullable=False, server_default="Draft")
    in_progress_status: Mapped[str] = mapped_column(String(64), nullable=False, server_default="")
    actions: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False, server_default="{}")
    requires_review: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("false"))
    review_resolves_on: Mapped[Any] = mapped_column(
        postgresql.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
    )
    supports_streaming: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("true"))
    display_mode: Mapped[str] = mapped_column(String(32), nullable=False, server_default="panel")
    summarizer_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    render_spec: Mapped[Any | None] = mapped_column(postgresql.JSONB(none_as_null=True), nullable=True)
    example_content: Mapped[Any | None] = mapped_column(postgresql.JSONB(none_as_null=True), nullable=True)
    mdx_source: Mapped[str | None] = mapped_column(Text, nullable=True)
    example_data: Mapped[Any | None] = mapped_column(postgresql.JSONB(none_as_null=True), nullable=True)
    created_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    owner_scope: Mapped[Any | None] = mapped_column(postgresql.JSONB(none_as_null=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )
    available: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("true"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=sa.true())

    __table_args__ = (
        sa.CheckConstraint("revision > 0", name="ck_artifacts_revision"),
        sa.CheckConstraint(_CATALOG_OWNER_SCOPE_CHECK, name="ck_artifacts_owner_scope"),
        Index("idx_artifacts_active_name", "name", unique=True, postgresql_where=sa.text("is_active = true")),
        sa.CheckConstraint("display_mode IN ('panel', 'inline')", name="check_artifacts_display_mode"),
        sa.CheckConstraint(
            "(render_spec IS NULL) = (example_content IS NULL)",
            name="ck_artifacts_render_spec_example_pair",
        ),
        sa.CheckConstraint(
            "render_spec IS NULL OR supports_streaming = false",
            name="ck_artifacts_render_spec_no_streaming",
        ),
        sa.CheckConstraint(
            "(mdx_source IS NULL) = (example_data IS NULL)",
            name="ck_artifacts_mdx_example_pair",
        ),
        sa.CheckConstraint(
            "mdx_source IS NULL OR supports_streaming = false",
            name="ck_artifacts_mdx_no_streaming",
        ),
        sa.CheckConstraint(
            "NOT (render_spec IS NOT NULL AND mdx_source IS NOT NULL)",
            name="ck_artifacts_one_definition",
        ),
        sa.CheckConstraint(
            "render_spec IS NULL AND example_content IS NULL",
            name="ck_artifacts_legacy_renderer_retired",
        ),
        Index("idx_artifacts_available_active", "available", "is_active"),
        Index("idx_artifacts_is_active", "is_active"),
        Index("idx_artifacts_created_at", "created_at"),
        Index("idx_artifacts_created_by", "created_by_user_id"),
    )


class ArtifactDefinitionVersion(Base):
    __tablename__ = "artifact_definition_versions"

    artifact_type_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("artifacts.id", ondelete="CASCADE"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    document: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False)
    superseded_by_user_id: Mapped[str | None] = mapped_column(String(255))
    superseded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (sa.CheckConstraint("revision > 0", name="ck_artifact_definition_versions_revision"),)


class GuardrailModel(Base):
    """Guardrail catalog row (per-tenant, code-declared + tenant-customizable).

    Registry analog of ``ArtifactModel``: ``framework.guardrails.registry.guardrail_registry``
    ships the code-owned defaults, tenant bootstrap upserts one row per guardrail,
    and ``AgentGuardrails`` records the agent bindings. The ``default_*`` columns
    are copied from the registry so "reset to default" is a pure DB operation.
    """

    __tablename__ = "guardrails"

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), nullable=False)
    label: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(String(1024), nullable=False, server_default="")
    stage: Mapped[str] = mapped_column(String(16), nullable=False, server_default="prompt")
    execution_mode: Mapped[str] = mapped_column(String(16), nullable=False, server_default="background")
    evaluator_type: Mapped[str] = mapped_column(String(64), nullable=False, server_default="llm")
    policy: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    config: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    replacement_message: Mapped[str] = mapped_column(Text, nullable=False)
    cadence: Mapped[str] = mapped_column(String(32), nullable=False)
    check_every_n_messages: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    on_violation: Mapped[str] = mapped_column(String(16), nullable=False, server_default="correct")
    available: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("true"))
    customized: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("false"))
    default_policy: Mapped[str | None] = mapped_column(Text, nullable=True)
    default_model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    default_config: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    default_replacement_message: Mapped[str] = mapped_column(Text, nullable=False)
    default_cadence: Mapped[str] = mapped_column(String(32), nullable=False)
    default_check_every_n_messages: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    default_on_violation: Mapped[str] = mapped_column(String(16), nullable=False, server_default="correct")
    created_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=sa.true())

    __table_args__ = (
        CheckConstraint("check_every_n_messages BETWEEN 1 AND 10000", name="check_guardrails_check_every_n_messages"),
        CheckConstraint(
            "default_check_every_n_messages BETWEEN 1 AND 10000",
            name="check_guardrails_default_check_every_n_messages",
        ),
        CheckConstraint(
            "on_violation = 'correct' OR (on_violation = 'replace' AND stage = 'response')",
            name="check_guardrails_on_violation",
        ),
        CheckConstraint(
            "default_on_violation = 'correct' OR (default_on_violation = 'replace' AND stage = 'response')",
            name="check_guardrails_default_on_violation",
        ),
        CheckConstraint("slug ~ '^[a-z0-9_]+$'", name="check_guardrails_slug"),
        CheckConstraint("cadence IN ('every_turn', 'first_message')", name="check_guardrails_cadence"),
        CheckConstraint(
            "default_cadence IN ('every_turn', 'first_message')",
            name="check_guardrails_default_cadence",
        ),
        CheckConstraint("stage IN ('prompt', 'response')", name="check_guardrails_stage"),
        CheckConstraint("execution_mode IN ('blocking', 'background')", name="check_guardrails_execution_mode"),
        CheckConstraint(
            "evaluator_type IN ('llm', 'deterministic')",
            name="check_guardrails_evaluator_type",
        ),
        CheckConstraint(
            "(evaluator_type = 'llm' AND policy IS NOT NULL AND model IS NOT NULL "
            "AND default_policy IS NOT NULL AND default_model IS NOT NULL) "
            "OR (evaluator_type = 'deterministic' AND policy IS NULL AND model IS NULL "
            "AND default_policy IS NULL AND default_model IS NULL)",
            name="check_guardrails_evaluator_fields",
        ),
        CheckConstraint("jsonb_typeof(config) = 'object'", name="check_guardrails_config_object"),
        CheckConstraint("jsonb_typeof(default_config) = 'object'", name="check_guardrails_default_config_object"),
        Index("idx_guardrails_slug", "slug", unique=True),
        Index("idx_guardrails_available_active", "available", "is_active"),
        Index("idx_guardrails_is_active", "is_active"),
    )


class MentionTypeModel(Base):
    """Tenant-configurable mention type catalog row."""

    __tablename__ = "mention_types"

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    label: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(String(1024), nullable=False, server_default="")
    trigger: Mapped[str] = mapped_column(String(4), nullable=False, server_default="@")
    icon: Mapped[str] = mapped_column(String(100), nullable=False, server_default="keyword-tag")
    icon_color: Mapped[str] = mapped_column(String(64), nullable=False, server_default="gray")
    provider_key: Mapped[str] = mapped_column(String(64), nullable=False)
    source_config: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    display_config: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    drawer_config: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    hover_config: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    enrichment_config: Mapped[Any] = mapped_column(
        postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
    )
    created_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=sa.true())

    __table_args__ = (
        CheckConstraint("key ~ '^[a-z0-9_]+$'", name="check_mention_types_key"),
        CheckConstraint("provider_key ~ '^[a-z0-9_]+$'", name="check_mention_types_provider_key"),
        CheckConstraint("length(btrim(trigger)) > 0", name="check_mention_types_trigger_nonempty"),
        CheckConstraint("trigger IN ('@', '#', '/')", name="check_mention_types_trigger_allowed"),
        Index("idx_mention_types_key", "key", unique=True, postgresql_where=sa.text("is_active = true")),
        Index("idx_mention_types_is_active", "is_active"),
        Index("idx_mention_types_trigger", "trigger"),
        Index("idx_mention_types_provider", "provider_key"),
    )


class MentionTypeAvailabilityModel(Base):
    """Tenant-wide mention availability override keyed by canonical mention key."""

    __tablename__ = "mention_type_availability"

    mention_type_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    available: Mapped[bool] = mapped_column(Boolean, nullable=False)

    __table_args__ = (CheckConstraint("mention_type_key ~ '^[a-z0-9_]+$'", name="check_mention_type_availability_key"),)


class KnowledgeBaseDeletion(Base):
    """Durable logical deletion and retryable physical purge, independent of the removed KB."""

    __tablename__ = "knowledge_base_deletions"
    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    kb_id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), nullable=False)
    kb_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    requested_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    kb_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_paths: Mapped[list[str]] = mapped_column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    include_legacy_uploads: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.true())
    job_id: Mapped[str | None] = mapped_column(String, ForeignKey("batch_jobs.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    orphan_verification_digest: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sa.text("0"))
    last_error_code: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint("jsonb_typeof(source_paths) = 'array'", name="kb_deletion_source_paths_array"),
        Index("idx_kb_deletions_job", "job_id", unique=True),
        Index(
            "idx_kb_deletions_pending_identity", "kb_id", unique=True, postgresql_where=sa.text("completed_at IS NULL")
        ),
    )


class KnowledgeBaseObjectDeletion(Base):
    """Durable per-object cleanup; retained independently of mutable source rows."""

    __tablename__ = "knowledge_base_object_deletions"
    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    kb_id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), nullable=False)
    kb_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    object_keys: Mapped[list[str]] = mapped_column(postgresql.ARRAY(Text), nullable=False)
    job_id: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sa.text("0"))
    last_error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    orphan_verification_digest: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint("cardinality(object_keys) BETWEEN 1 AND 1000", name="kb_object_deletion_bounded_keys"),
        Index("idx_kb_object_deletions_job", "job_id", unique=True),
        Index("idx_kb_object_deletions_pending", "kb_id", postgresql_where=sa.text("completed_at IS NULL")),
    )


class KnowledgeBaseStorageWrite(Base):
    """An unsettled object-store write that a KB purge must not overtake."""

    __tablename__ = "knowledge_base_storage_writes"
    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    kb_id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), nullable=False)
    kb_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    object_key: Mapped[str] = mapped_column(Text, nullable=False)
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    writer_process_id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), nullable=False)
    writer_instance: Mapped[str] = mapped_column(Text, nullable=False)
    writer_pid: Mapped[int] = mapped_column(Integer, nullable=False)
    writer_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    writer_job_id: Mapped[str | None] = mapped_column(String, nullable=True)
    last_error_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (Index("idx_kb_storage_writes_identity", "kb_id"),)


class KnowledgeBaseModel(Base):
    """Knowledge base metadata table."""

    __tablename__ = "knowledge_bases"

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_public: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default=sa.false())
    created_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)  # Auth0 user ID string
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    config: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False)
    s3_bucket: Mapped[str | None] = mapped_column(String(255))
    s3_prefix: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )
    enrichment_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    available: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=sa.text("true"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=sa.true())
    source_index_empty: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("false"))
    extra_metadata: Mapped[Any | None] = mapped_column(postgresql.JSONB)
    owner_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    owner_scope_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    owner_scope_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    owner_classification_receipt: Mapped[Any | None] = mapped_column(postgresql.JSONB, nullable=True)
    owner_quarantine_receipt: Mapped[Any | None] = mapped_column(postgresql.JSONB, nullable=True)

    # Relationships
    documents = orm_relationship("KBDocumentModel", back_populates="knowledge_base", cascade="all, delete-orphan")

    # Indexes
    __table_args__ = (
        CheckConstraint("NOT (source_index_empty AND is_active)", name="ck_knowledge_bases_empty_index_inactive"),
        Index("idx_knowledge_bases_is_active", "is_active"),
        Index("idx_knowledge_bases_available_active", "available", "is_active"),
        Index("idx_knowledge_bases_created_at", "created_at"),
        Index("idx_knowledge_bases_public", "is_public"),
        Index("idx_knowledge_bases_created_by", "created_by_user_id"),
        Index(
            "idx_knowledge_bases_owner_scope",
            "owner_provider",
            "owner_scope_type",
            "owner_scope_id",
            "is_active",
        ),
        Index(
            "uq_knowledge_bases_scoped_name",
            "owner_provider",
            "owner_scope_type",
            "owner_scope_id",
            "name",
            unique=True,
            postgresql_where=sa.text("owner_provider IS NOT NULL"),
        ),
        Index(
            "uq_knowledge_bases_legacy_name",
            "name",
            unique=True,
            postgresql_where=sa.text("owner_provider IS NULL"),
        ),
        CheckConstraint(
            "(owner_provider IS NULL AND owner_scope_type IS NULL AND owner_scope_id IS NULL) OR "
            "(owner_provider IS NOT NULL AND btrim(owner_provider) <> '' "
            "AND owner_scope_type IS NOT NULL AND btrim(owner_scope_type) <> '' "
            "AND owner_scope_id IS NOT NULL AND btrim(owner_scope_id) <> '')",
            name="ck_knowledge_bases_owner_scope_complete",
        ),
    )


class KBSourceFileModel(Base):
    """Durable source custody and publication fence, independent of extracted chunks."""

    __tablename__ = "kb_source_files"

    kb_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), primary_key=True
    )
    document_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    object_key: Mapped[str] = mapped_column(String(1000), nullable=False)
    source_file: Mapped[str] = mapped_column(String(500), nullable=False)
    original_filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    media_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    checksum_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    generation: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), nullable=False, default=uuid.uuid4)
    processing_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    published_generation: Mapped[uuid.UUID | None] = mapped_column(postgresql.UUID(as_uuid=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    replaces_document_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    replaces_generation: Mapped[uuid.UUID | None] = mapped_column(postgresql.UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("kb_id", "object_key", name="uq_kb_source_files_object_key"),
        CheckConstraint(
            "state IN ('uploaded', 'queued', 'processing', 'indexed', 'empty', 'failed', 'removed')",
            name="ck_kb_source_files_state",
        ),
        CheckConstraint("size_bytes IS NULL OR size_bytes >= 0", name="ck_kb_source_files_size"),
        CheckConstraint(
            "checksum_sha256 IS NULL OR checksum_sha256 ~ '^[0-9a-f]{64}$'", name="ck_kb_source_files_checksum"
        ),
        CheckConstraint("processing_fingerprint ~ '^[0-9a-f]{64}$'", name="ck_kb_source_files_processing_fingerprint"),
        CheckConstraint(
            "(replaces_document_id IS NULL) = (replaces_generation IS NULL) "
            "AND (replaces_document_id IS NULL OR replaces_document_id <> document_id)",
            name="ck_kb_source_files_replacement",
        ),
    )


class KBDocumentModel(Base):
    """Knowledge base document chunks with vector embeddings."""

    __tablename__ = "kb_documents"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    kb_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), nullable=False
    )
    document_id: Mapped[str] = mapped_column(Text, nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    text_search_config: Mapped[str] = mapped_column(
        postgresql.REGCONFIG, nullable=False, server_default=sa.text("'english'::regconfig")
    )
    chunk_metadata: Mapped[Any | None] = mapped_column(postgresql.JSONB)
    embedding: Mapped[Any | None] = mapped_column(VECTOR(1536))
    content_tsvector: Mapped[Any | None] = mapped_column(
        TSVECTOR, sa.Computed("to_tsvector('english', content)", persisted=True), deferred=True
    )
    # Field vectors, one fixed column per ``KB_VECTOR_FIELDS`` entry.
    title_embedding: Mapped[Any | None] = mapped_column(VECTOR(1536), nullable=True, deferred=True)
    description_embedding: Mapped[Any | None] = mapped_column(VECTOR(1536), nullable=True, deferred=True)
    context_embedding: Mapped[Any | None] = mapped_column(VECTOR(1536), nullable=True, deferred=True)

    # File tracking for incremental updates
    source_file: Mapped[str] = mapped_column(Text, nullable=False)
    s3_key: Mapped[str | None] = mapped_column(Text)
    file_hash: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )

    # Relationship
    knowledge_base = orm_relationship("KnowledgeBaseModel", back_populates="documents")

    # Constraints and indexes
    __table_args__ = (
        sa.UniqueConstraint("kb_id", "document_id", "chunk_index", name="uq_kb_document_chunk"),
        CheckConstraint(
            "s3_key IS NOT NULL AND s3_key <> '' AND btrim(s3_key) = s3_key",
            name="ck_kb_documents_source_object_key",
        ),
        Index("idx_kb_documents_kb_id", "kb_id"),
        Index("idx_kb_documents_document_id", "document_id"),
        Index("idx_kb_documents_kb_chunk", "kb_id", "chunk_index"),
        Index("idx_kb_documents_file_hash", "file_hash"),
        Index("idx_kb_documents_s3_key", "s3_key"),
        Index("idx_kb_documents_src_idx", "kb_id", "source_file", "chunk_index"),
        Index("idx_kb_documents_fts", "content_tsvector", postgresql_using="gin"),
        Index(
            "idx_kb_documents_language_fts",
            sa.text("to_tsvector(text_search_config, content)"),
            postgresql_using="gin",
            postgresql_where=sa.text("text_search_config <> 'pg_catalog.english'::regconfig"),
        ),
        Index("idx_kb_documents_meta", "chunk_metadata", postgresql_using="gin"),
    )


class UserSettings(Base):
    """User-level settings.

    In database-per-tenant architecture, user_id is the Auth0 user ID string.
    """

    __tablename__ = "user_settings"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
    )
    user_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)  # Auth0 user ID string
    settings: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )


class UserBudgetConfig(Base):
    """Per-user LLM budget configuration."""

    __tablename__ = "user_budget_config"

    user_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    monthly_budget_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric(10, 2), nullable=True)
    updated_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        Index(
            "idx_user_budget_config_updated_at",
            sa.column("updated_at").desc(),
        ),
    )


# Physical default installed by revision 0388_retire_bedrock_claude_eol_models.
# Provisioning separately writes the active platform catalog for new tenants.
_SCHEMA_ENABLED_MODELS = (
    "openai/gpt-5.5",
    "openai/gpt-5.5-pro",
    "openai/gpt-5.4",
    "openai/gpt-5.4-mini",
    "openai/gpt-5.4-nano",
    "anthropic/claude-opus-4-5-20251101",
    "anthropic/claude-opus-4-6",
    "anthropic/claude-sonnet-4-6",
    "anthropic/claude-opus-4-7",
    "anthropic/claude-opus-4-8",
    "anthropic/claude-sonnet-4-5-20250929",
    "anthropic/claude-haiku-4-5-20251001",
    "bedrock/anthropic.claude-sonnet-5-5",
    "xai/grok-3",
    "xai/grok-3-mini",
    "xai/grok-4",
    "xai/grok-4.3",
    "xai/grok-4.20",
    "xai/grok-4.20-0309-reasoning",
    "xai/grok-4.20-non-reasoning",
    "xai/grok-4.20-0309-non-reasoning",
    "xai/grok-4.20-multi-agent",
    "xai/grok-4.20-multi-agent-0309",
    "xai/grok-4-1-fast-reasoning",
    "xai/grok-4-1-fast-non-reasoning",
    "gemini/gemini-3.1-pro-preview",
    "gemini/gemini-3-flash-preview",
    "gemini/gemini-3.5-flash",
    "gemini/gemini-3.1-flash-lite",
    "gemini/gemini-2.5-flash-lite",
    "openrouter/cohere/north-mini-code:free",
    "openrouter/deepseek/deepseek-v4-flash",
    "openrouter/deepseek/deepseek-v4-pro",
    "openrouter/google/gemma-3-27b-it",
    "openrouter/meta-llama/llama-3.3-70b-instruct",
    "openrouter/meta/muse-spark-1.1",
    "openrouter/minimax/minimax-m3",
    "openrouter/mistralai/codestral-2508",
    "openrouter/mistralai/mistral-large-2512",
    "openrouter/moonshotai/kimi-k3",
    "openrouter/openai/gpt-oss-safeguard-20b",
    "openrouter/poolside/laguna-s-2.1",
    "openrouter/qwen/qwen3-235b-a22b-thinking-2507",
    "openrouter/qwen/qwen3.7-max",
    "openrouter/thinkingmachines/inkling",
    "openrouter/z-ai/glm-5.2",
)


class TenantConfigModel(Base):
    """Singleton tenant-scoped configuration row."""

    __tablename__ = "tenant_config"

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    llm_key_mode: Mapped[str] = mapped_column(Text, nullable=False, server_default="platform")
    llm_disabled_providers: Mapped[Any] = mapped_column(
        postgresql.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
    )
    llm_disabled_models: Mapped[Any] = mapped_column(
        postgresql.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
    )
    llm_enabled_models: Mapped[Any] = mapped_column(
        postgresql.JSONB,
        nullable=False,
        # allow[QRY-5/formatted-sql:module-constant]: _SCHEMA_ENABLED_MODELS is a literal tuple of model ids
        server_default=sa.text(f"'{json.dumps(_SCHEMA_ENABLED_MODELS)}'::jsonb"),
    )
    llm_enabled_embedding_models: Mapped[Any] = mapped_column(
        postgresql.JSONB,
        nullable=False,
        server_default=sa.text("'[\"openai/text-embedding-3-small\"]'::jsonb"),
    )
    llm_helper_models: Mapped[Any] = mapped_column(
        postgresql.JSONB,
        nullable=False,
        server_default=sa.text("'{}'::jsonb"),
    )
    service_tier: Mapped[str | None] = mapped_column(String(32), nullable=True)
    web_search_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    default_model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    default_image_generation_model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    default_decision_model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    default_council_models: Mapped[Any] = mapped_column(
        postgresql.JSONB,
        nullable=False,
        server_default=sa.text("'[]'::jsonb"),
    )
    website_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    favicon_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    logo_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    icon_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    agent_display_names: Mapped[Any] = mapped_column(
        postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
    )
    chat_settings: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    updated_by_user_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "llm_key_mode = ANY (ARRAY['platform'::text, 'byo'::text])",
            name="ck_tenant_config_llm_key_mode",
        ),
        CheckConstraint(
            "service_tier IS NULL OR service_tier IN ('auto', 'default', 'flex', 'priority')",
            name="ck_tenant_config_service_tier",
        ),
    )


class PromptConfig(Base):
    """Per-agent persisted prompt assembly config."""

    __tablename__ = "prompt_configs"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
    )
    agent_id: Mapped[str] = mapped_column(String(255), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)  # NULL means tenant default
    block_ids: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    custom_instructions: Mapped[str | None] = mapped_column(Text, nullable=True)
    configuration_source: Mapped[str] = mapped_column(String(32), nullable=False, server_default="system_default")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sa.text("1"))
    created_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "configuration_source IN ('system_default', 'tenant_custom', 'user_override')",
            name="ck_prompt_configs_configuration_source",
        ),
        CheckConstraint("revision >= 1", name="ck_prompt_configs_revision_positive"),
        Index("idx_prompt_configs_agent_user", "agent_id", "user_id", unique=True),
        Index(
            "idx_prompt_configs_tenant_default",
            "agent_id",
            unique=True,
            postgresql_where=sa.text("user_id IS NULL"),
        ),
        Index("idx_prompt_configs_user_id", "user_id"),
    )


class AgentDefinitionVersion(Base):
    __tablename__ = "agent_definition_versions"
    agent_id: Mapped[str] = mapped_column(String(255), ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    revision: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    document: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False)
    superseded_by_user_id: Mapped[str | None] = mapped_column(String(255))
    superseded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (sa.CheckConstraint("revision > 0", name="ck_agent_definition_versions_revision"),)


class PromptBlockDefinitionVersion(Base):
    __tablename__ = "prompt_block_definition_versions"

    prompt_block_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("prompt_blocks.id", ondelete="CASCADE"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    document: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False)
    superseded_by_user_id: Mapped[str | None] = mapped_column(String(255))
    superseded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (sa.CheckConstraint("revision > 0", name="ck_prompt_block_definition_versions_revision"),)


class PromptBlock(Base):
    """DB-backed prompt block row."""

    __tablename__ = "prompt_blocks"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(String(1024), nullable=False, server_default="")
    message: Mapped[str] = mapped_column(String(16), nullable=False, server_default="system")
    block_type: Mapped[str] = mapped_column(String(16), nullable=False, server_default="static")
    mode: Mapped[str] = mapped_column(String(16), nullable=False, server_default="cached")
    scope: Mapped[str] = mapped_column(String(32), nullable=False, server_default="conversation")
    tags: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    order_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ttl: Mapped[int | None] = mapped_column(Integer, nullable=True)
    agents: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    owner_agent_id: Mapped[str | None] = mapped_column(
        String(255), ForeignKey("agents.id", ondelete="CASCADE"), nullable=True
    )
    owner_scope: Mapped[Any | None] = mapped_column(postgresql.JSONB(none_as_null=True), nullable=True)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    previous: Mapped[Any | None] = mapped_column(postgresql.JSONB, nullable=True)
    available: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("true"))
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sa.text("1"))
    created_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=sa.true())

    __table_args__ = (
        CheckConstraint(
            "owner_scope IS NULL OR jsonb_typeof(owner_scope) = 'object'::text AND owner_scope ?& "
            "ARRAY['provider'::text, 'scope_type'::text, 'scope_id'::text] AND jsonb_typeof(owner_scope -> "
            "'provider'::text) = 'string'::text AND jsonb_typeof(owner_scope -> 'scope_type'::text) = "
            "'string'::text AND jsonb_typeof(owner_scope -> 'scope_id'::text) = 'string'::text AND "
            "length(owner_scope ->> 'provider'::text) > 0 AND length(owner_scope ->> 'scope_id'::text) > 0",
            name="ck_prompt_blocks_owner_scope",
        ),
        CheckConstraint("message IN ('system', 'user')", name="ck_prompt_blocks_message"),
        CheckConstraint("block_type IN ('static', 'dynamic')", name="ck_prompt_blocks_type"),
        CheckConstraint("mode IN ('cached', 'real_time')", name="ck_prompt_blocks_mode"),
        CheckConstraint("scope IN ('conversation', 'turn')", name="ck_prompt_blocks_scope"),
        CheckConstraint(
            "(block_type = 'static' AND body IS NOT NULL) OR block_type = 'dynamic'",
            name="ck_prompt_blocks_body_by_type",
        ),
        CheckConstraint("revision >= 1", name="ck_prompt_blocks_revision_positive"),
        CheckConstraint(
            "owner_agent_id IS NULL OR agents = '[]'::jsonb",
            name="ck_prompt_blocks_owner_agents_exclusive",
        ),
        Index(
            "uq_prompt_blocks_active_shared_name",
            "name",
            unique=True,
            postgresql_where=sa.text("is_active IS TRUE AND owner_agent_id IS NULL"),
        ),
        Index(
            "uq_prompt_blocks_active_owner_name",
            "owner_agent_id",
            "name",
            unique=True,
            postgresql_where=sa.text("is_active IS TRUE AND owner_agent_id IS NOT NULL"),
        ),
        Index("idx_prompt_blocks_owner_agent_id", "owner_agent_id"),
        Index("idx_prompt_blocks_available_active", "available", "is_active"),
        Index("idx_prompt_blocks_created_by", "created_by_user_id"),
        Index("idx_prompt_blocks_order", "order_index"),
    )


class Memory(Base):
    """Agent-maintained user memory rows."""

    __tablename__ = "memories"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
    )
    owner_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    scope: Mapped[str] = mapped_column(String(50), nullable=False)
    agent_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    kind: Mapped[str] = mapped_column(String(50), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    source_conversation_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    scope_partition_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    content_tsvector: Mapped[Any | None] = mapped_column(
        TSVECTOR, sa.Computed("to_tsvector('english', content)", persisted=True), deferred=True
    )
    content_embedding: Mapped[Any | None] = mapped_column(VECTOR(1536), nullable=True, deferred=True)
    content_embedding_model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("scope IN ('user', 'agent')", name="ck_memories_scope"),
        CheckConstraint("kind IN ('core', 'archival')", name="ck_memories_kind"),
        CheckConstraint(
            "(scope = 'user' AND agent_id IS NULL) OR (scope = 'agent' AND agent_id IS NOT NULL)",
            name="ck_memories_agent_scope",
        ),
        CheckConstraint("btrim(content) <> ''", name="ck_memories_content_nonempty"),
        Index("idx_memories_owner_scope_kind", "owner_user_id", "scope", "kind"),
        Index("idx_memories_owner_agent_kind", "owner_user_id", "agent_id", "kind"),
        Index(
            "idx_memories_owner_partition_kind",
            "owner_user_id",
            "scope_partition_key",
            "kind",
        ),
        Index(
            "idx_memories_management_cursor",
            "owner_user_id",
            "scope_partition_key",
            sa.text("(\nCASE\n    WHEN kind::text = 'core'::text THEN 1\n    ELSE 0\nEND) DESC"),
            sa.text("(\nCASE\n    WHEN scope::text = 'user'::text THEN 1\n    ELSE 0\nEND) DESC"),
            sa.text("updated_at DESC"),
            sa.text("id DESC"),
        ),
        Index("idx_memories_fts", "content_tsvector", postgresql_using="gin"),
    )


class McpServer(Base):
    """Tenant-local MCP Streamable HTTP server configuration."""

    __tablename__ = "mcp_servers"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    icon: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    endpoint_url: Mapped[str] = mapped_column(Text, nullable=False)
    available: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.true())
    auth_type: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default=sa.text("'none'::character varying")
    )
    trust_read_only_hints: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.false())
    tenant_context_header: Mapped[str | None] = mapped_column(String(255), nullable=True)
    oauth_issuer: Mapped[str | None] = mapped_column(Text, nullable=True)
    oauth_client_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    oauth_client_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    oauth_scopes: Mapped[str | None] = mapped_column(Text, nullable=True)
    oauth_resource: Mapped[str | None] = mapped_column(Text, nullable=True)
    directory_topic: Mapped[str] = mapped_column(String(24), nullable=False, server_default="tools")
    catalog_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_catalog: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    catalog_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_discovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint("auth_type IN ('none', 'static_headers', 'oauth')", name="check_mcp_servers_auth_type"),
        Index("idx_mcp_servers_name", "name", unique=True),
        Index("idx_mcp_servers_available", "available"),
    )


class AgentMcpServer(Base):
    """An agent's explicit server grant, independent of imported remote tools."""

    __tablename__ = "agent_mcp_servers"

    agent_id: Mapped[str] = mapped_column(String(255), ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    server_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.true())
    initial_import_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.false())
    assigned_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (Index("ix_agent_mcp_servers_server_id", "server_id"),)


class McpCredential(Base):
    """Encrypted tenant/user credentials for MCP servers."""

    __tablename__ = "mcp_credentials"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    server_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("mcp_servers.id", ondelete="CASCADE"), nullable=False
    )
    credential_scope: Mapped[str] = mapped_column(String(16), nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    auth_type: Mapped[str] = mapped_column(String(64), nullable=False)
    encrypted_payload: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="active")
    background_safe: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("false"))
    refreshable: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("false"))
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    oauth_grant_id: Mapped[uuid.UUID | None] = mapped_column(postgresql.UUID(as_uuid=True), nullable=True)
    tool_projection_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    tool_projection_refresh_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint("credential_scope IN ('tenant', 'user')", name="check_mcp_credentials_scope"),
        CheckConstraint(
            "(credential_scope = 'tenant' AND user_id IS NULL) OR "
            "(credential_scope = 'user' AND user_id IS NOT NULL AND user_id = btrim(user_id) AND user_id <> '')",
            name="check_mcp_credentials_user_scope",
        ),
        CheckConstraint(
            "auth_type IN ('none', 'static_headers', 'oauth')",
            name="check_mcp_credentials_auth_type",
        ),
        CheckConstraint(
            "status IN ('active', 'disabled', 'needs_reauth', 'pending_projection')",
            name="check_mcp_credentials_status",
        ),
        Index("idx_mcp_credentials_server", "server_id"),
        Index("idx_mcp_credentials_user", "user_id"),
        Index(
            "idx_mcp_credentials_projection_refresh_due",
            "tool_projection_refreshed_at",
            "updated_at",
            postgresql_where=sa.text("auth_type = 'oauth' AND credential_scope = 'user' AND status = 'active'"),
        ),
        Index(
            "uq_mcp_credentials_server_scope_user",
            "server_id",
            "credential_scope",
            sa.text("COALESCE(user_id, '')"),
            unique=True,
        ),
    )


class McpUserToolAccess(Base):
    """Last tool catalog observed through one user's OAuth credential."""

    __tablename__ = "mcp_user_tool_access"

    server_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        ForeignKey("mcp_servers.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    remote_tool_name: Mapped[str] = mapped_column(String(255), primary_key=True)
    tool_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    credential_grant_id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), nullable=False)
    discovered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "user_id = btrim(user_id) AND user_id <> ''",
            name="check_mcp_user_tool_access_user_id",
        ),
        CheckConstraint(
            "tool_digest ~ '^[0-9a-f]{64}$'",
            name="check_mcp_user_tool_access_digest",
        ),
    )


class McpRegisteredOauthClient(Base):
    """Encrypted dynamic OAuth registration shared by this server's users."""

    __tablename__ = "mcp_registered_oauth_clients"
    server_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True
    )
    client_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    issuer: Mapped[str] = mapped_column(Text, nullable=False)
    redirect_uri: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_payload: Mapped[Any] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    __table_args__ = (
        CheckConstraint("client_key ~ '^[0-9a-f]{64}$'", name="check_mcp_registered_oauth_client_key"),
        CheckConstraint("jsonb_typeof(encrypted_payload) = 'object'", name="check_mcp_registered_oauth_client_payload"),
    )


class McpOauthState(Base):
    """Short-lived MCP OAuth authorization-flow state."""

    __tablename__ = "mcp_oauth_states"
    __mapper_args__ = {"eager_defaults": True}

    state: Mapped[str] = mapped_column(String(255), primary_key=True)
    server_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("mcp_servers.id", ondelete="CASCADE"), nullable=False
    )
    credential_grant_id: Mapped[uuid.UUID | None] = mapped_column(postgresql.UUID(as_uuid=True), nullable=True)
    credential_scope: Mapped[str] = mapped_column(String(16), nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    redirect_uri: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_payload: Mapped[Any] = mapped_column(JSONB, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    flow_status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    failure_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint("credential_scope IN ('tenant', 'user')", name="check_mcp_oauth_states_scope"),
        CheckConstraint(
            "flow_status IN ('pending', 'completed', 'failed')",
            name="check_mcp_oauth_states_flow_status",
        ),
        CheckConstraint(
            "(credential_scope = 'tenant' AND user_id IS NULL) OR "
            "(credential_scope = 'user' AND user_id IS NOT NULL AND user_id = btrim(user_id) AND user_id <> '')",
            name="check_mcp_oauth_states_user_scope",
        ),
        Index("idx_mcp_oauth_states_expires_at", "expires_at"),
    )


class IntegrationFailureLedger(Base):
    __tablename__ = "integration_failure_ledger"
    user_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    entry_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    conversation_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    missing_capabilities: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default="[]")
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False)
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_failure_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    __table_args__ = (
        CheckConstraint("consecutive_failures >= 0", name="check_integration_failure_count"),
        CheckConstraint(
            "reason IN ('transport', 'protocol', 'missing_capabilities', 'needs_reauth', 'not_connected')",
            name="check_integration_failure_reason",
        ),
        CheckConstraint("jsonb_typeof(missing_capabilities) = 'array'", name="check_integration_failure_capabilities"),
    )


class IntegrationActionRequest(Base):
    __tablename__ = "integration_action_requests"
    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    agent_id: Mapped[str] = mapped_column(String(255), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    call_id: Mapped[str] = mapped_column(String(255), nullable=False)
    root_call_id: Mapped[str] = mapped_column(String(255), nullable=False)
    original_user_seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    topic: Mapped[str] = mapped_column(String(24), nullable=False)
    trigger: Mapped[str] = mapped_column(String(24), nullable=False)
    origin: Mapped[str] = mapped_column(String(24), nullable=False)
    entries: Mapped[Any] = mapped_column(JSONB, nullable=False)
    action_context: Mapped[Any] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_entry_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    connected_part_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    action_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    action_entry_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    action_flow_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    credential_grant_id: Mapped[uuid.UUID | None] = mapped_column(postgresql.UUID(as_uuid=True), nullable=True)
    connection_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    __table_args__ = (
        CheckConstraint("trigger IN ('user_asked', 'proactive')", name="check_integration_action_trigger"),
        CheckConstraint("origin IN ('suggestion', 'tool_failure')", name="check_integration_action_origin"),
        CheckConstraint("topic ~ '^[a-z]+( [a-z]+)?$'", name="check_integration_action_topic"),
        CheckConstraint("jsonb_typeof(entries) = 'array'", name="check_integration_action_entries"),
        CheckConstraint("jsonb_typeof(action_context) = 'object'", name="check_integration_action_context"),
        UniqueConstraint("conversation_id", "root_call_id", "origin", name="uq_integration_action_turn_origin"),
        Index("idx_integration_action_conversation_user", "conversation_id", "user_id", "created_at"),
        Index(
            "idx_integration_action_flow",
            "action_flow_id",
            unique=True,
            postgresql_where=sa.text("action_flow_id IS NOT NULL"),
        ),
        Index(
            "idx_integration_action_pending_grant",
            "credential_grant_id",
            postgresql_where=sa.text("resolved_at IS NULL AND dismissed_at IS NULL"),
        ),
    )


class ToolModel(Base):
    """Tool table for persistent tool storage.

    Tool-agent assignments are managed via the agent_tools junction table.
    """

    __tablename__ = "tools"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    created_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)  # Auth0 user ID string

    # Tool identification
    name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Tool implementation
    function_code: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )  # For dynamic tools; None for code-based tools

    # Tool configuration (JSON)
    configuration: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    # configuration includes: tags, group, icon, icon_color, icon_variant, animation_type,
    # args_schema, param_descriptions, examples, secure_execution, execution_timeout,
    # llm_usage, approval_config

    # Lifecycle owner: system, mcp_server, toolkit, or custom.
    source: Mapped[str] = mapped_column(String(32), nullable=False)

    # Metadata
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )
    # Workspace switch: an unavailable tool is not assignable and is not offered to the model in any run.
    available: Mapped[bool] = mapped_column(Boolean, server_default=sa.true(), nullable=False)
    # Set when the tool is deleted; the row stays so saved conversations that reference it still resolve.
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    extra_metadata: Mapped[Any] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb")
    )

    # Indexes
    __table_args__ = (
        Index("idx_tools_available_archived", "available", "archived_at"),
        Index("idx_tools_source", "source"),
        Index("idx_tools_created_by_user", "created_by_user_id"),
        CheckConstraint(
            "source IN ('system', 'mcp_server', 'toolkit', 'custom')",
            name="check_tools_source",
        ),
        CheckConstraint("jsonb_typeof(extra_metadata) = 'object'", name="check_tools_extra_metadata_object"),
    )


class ToolDefinitionVersion(Base):
    """A prior authored definition, without workspace grants or host credential-store records."""

    __tablename__ = "tool_definition_versions"

    tool_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("tools.id", ondelete="CASCADE"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    document: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False)
    superseded_by_user_id: Mapped[str | None] = mapped_column(String(255))
    superseded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (sa.CheckConstraint("revision > 0", name="ck_tool_definition_versions_revision"),)


class SandboxCredentialPolicy(Base):
    """Tenant-local, irreversible raw credential retirement evidence."""

    __tablename__ = "sandbox_credential_policy"
    singleton: Mapped[bool] = mapped_column(Boolean, primary_key=True, server_default=sa.true())
    catalog_revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="1")
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retirement_catalog_revision: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    inventory_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    review_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    proof_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reviewed_by_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    change_id_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    runtime_rollout_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    __table_args__ = (
        CheckConstraint("singleton", name="sandbox_credential_policy_singleton_check"),
        CheckConstraint("catalog_revision > 0", name="sandbox_credential_policy_catalog_revision_check"),
        CheckConstraint("(retired_at IS NULL) = (inventory_sha256 IS NULL)", name="sandbox_credential_policy_check"),
    )


class SandboxLegacyCredentialGrant(Base):
    """Only tools already saved before 0393 receive this capability."""

    __tablename__ = "sandbox_legacy_credential_grants"
    tool_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("tools.id", ondelete="CASCADE"), primary_key=True
    )


class SandboxCredentialWorkflowProof(Base):
    """Actual execution evidence without source, arguments, results or credentials."""

    __tablename__ = "sandbox_credential_workflow_proofs"
    tool_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("tools.id", ondelete="CASCADE"), primary_key=True
    )
    source_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    execution_contract_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    runtime: Mapped[str] = mapped_column(String(16), primary_key=True)
    last_success_call_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_actor_user_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_access_observed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.false())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        CheckConstraint("runtime IN ('deno','sugarbun')", name="sandbox_credential_workflow_proofs_runtime_check"),
    )


class AgentSubagents(Base):
    """Agent sub-agent relationships (parent-child).

    Maps which sub-agents belong to which parent agents.
    """

    __tablename__ = "agent_subagents"

    parent_id: Mapped[str] = mapped_column(String(255), ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    child_id: Mapped[str] = mapped_column(String(255), ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=sa.text("true"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint("parent_id != child_id", name="no_self_reference"),
        Index("idx_agent_subagents_parent", "parent_id"),
        Index("idx_agent_subagents_child", "child_id"),
        Index("idx_agent_subagents_active", "parent_id", "is_active"),
    )


class AgentTools(Base):
    """Agent tool assignments (many-to-many).

    Maps which tools are available to which agents.
    """

    __tablename__ = "agent_tools"

    agent_id: Mapped[str] = mapped_column(String(255), ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    tool_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("tools.id", ondelete="CASCADE"), primary_key=True
    )
    config: Mapped[Any] = mapped_column(JSONB, server_default="{}", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=sa.text("true"), nullable=False)
    assignment_source: Mapped[str] = mapped_column(String(32), server_default="user", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "assignment_source IN ('system_default', 'user')",
            name="check_agent_tools_assignment_source",
        ),
        CheckConstraint("jsonb_typeof(config) = 'object'", name="check_agent_tools_config_object"),
        Index("idx_agent_tools_agent", "agent_id"),
        Index("idx_agent_tools_tool", "tool_id"),
        Index("idx_agent_tools_active", "is_active"),
    )


class AgentKnowledgeBases(Base):
    """Agent knowledge base assignments (many-to-many)."""

    __tablename__ = "agent_knowledge_bases"

    agent_id: Mapped[str] = mapped_column(String(255), ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), primary_key=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=sa.text("true"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("idx_agent_knowledge_bases_agent", "agent_id"),
        Index("idx_agent_knowledge_bases_kb", "knowledge_base_id"),
        Index("idx_agent_knowledge_bases_active", "is_active"),
    )


class AgentSkills(Base):
    """Agent skill assignments (many-to-many)."""

    __tablename__ = "agent_skills"

    agent_id: Mapped[str] = mapped_column(String(255), ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    skill_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("skills.id", ondelete="CASCADE"), primary_key=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=sa.text("true"), nullable=False)
    assignment_source: Mapped[str] = mapped_column(String(32), server_default="user", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint("assignment_source IN ('system_default', 'user')", name="check_agent_skills_assignment_source"),
        Index("idx_agent_skills_agent", "agent_id"),
        Index("idx_agent_skills_skill", "skill_id"),
        Index("idx_agent_skills_active", "is_active"),
    )


class AgentArtifacts(Base):
    """Agent artifact assignments (many-to-many)."""

    __tablename__ = "agent_artifacts"

    agent_id: Mapped[str] = mapped_column(String(255), ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    artifact_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("artifacts.id", ondelete="CASCADE"), primary_key=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=sa.text("true"), nullable=False)
    assignment_source: Mapped[str] = mapped_column(String(32), server_default="user", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "assignment_source IN ('system_default', 'user')",
            name="check_agent_artifacts_assignment_source",
        ),
        Index("idx_agent_artifacts_agent", "agent_id"),
        Index("idx_agent_artifacts_artifact", "artifact_id"),
        Index("idx_agent_artifacts_active", "is_active"),
    )


class AgentGuardrails(Base):
    """Agent guardrail assignments (many-to-many).

    The row is also the per-agent guardrail instance: assignment snapshots the catalog's editable settings here, and
    agent editing changes them. Stage, execution mode, evaluator and label stay on the ``guardrails`` catalog row,
    which runtime and settings reads join by ``guardrail_id``.
    """

    __tablename__ = "agent_guardrails"

    agent_id: Mapped[str] = mapped_column(String(255), ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    guardrail_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), ForeignKey("guardrails.id", ondelete="RESTRICT"), primary_key=True
    )
    instance_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), nullable=False, server_default=sa.text("gen_random_uuid()")
    )
    policy: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    config: Mapped[Any] = mapped_column(postgresql.JSONB, nullable=False)
    replacement_message: Mapped[str] = mapped_column(Text, nullable=False)
    cadence: Mapped[str] = mapped_column(String(32), nullable=False)
    check_every_n_messages: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    on_violation: Mapped[str] = mapped_column(String(16), nullable=False, server_default="correct")
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=sa.text("true"), nullable=False)
    assignment_source: Mapped[str] = mapped_column(String(32), server_default="user", nullable=False)
    created_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    __table_args__ = (
        Index(
            "uq_agent_guardrails_instance_id",
            "instance_id",
            unique=True,
        ),
        CheckConstraint(
            "check_every_n_messages BETWEEN 1 AND 10000", name="check_agent_guardrails_check_every_n_messages"
        ),
        CheckConstraint("on_violation IN ('correct', 'replace')", name="check_agent_guardrails_on_violation"),
        CheckConstraint(
            "assignment_source IN ('system_default', 'user')",
            name="check_agent_guardrails_assignment_source",
        ),
        CheckConstraint(
            "cadence IN ('every_turn', 'first_message')",
            name="check_agent_guardrails_cadence",
        ),
        CheckConstraint(
            "jsonb_typeof(config) = 'object'",
            name="check_agent_guardrails_config_object",
        ),
        Index("idx_agent_guardrails_agent", "agent_id"),
        Index("idx_agent_guardrails_guardrail", "guardrail_id"),
        Index("idx_agent_guardrails_active", "is_active"),
    )


class ArtifactInstance(Base):
    """Per-conversation artifact instance.

    Stores the structured content and user-interaction state of an artifact
    that an agent has emitted into a conversation (an email draft, meeting
    scheduler, etc.). Distinct from ``ArtifactModel`` (table ``artifacts``)
    which holds the catalog of artifact types.
    """

    __tablename__ = "artifact_instances"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    artifact_type: Mapped[str] = mapped_column(String(50), nullable=False)  # references ArtifactModel.name
    content: Mapped[Any] = mapped_column(JSONB, nullable=False)
    state: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default="{}")
    created_by_part_id: Mapped[str | None] = mapped_column(
        String(255)
    )  # Soft reference (no FK — artifact is created mid-stream before part row exists)
    updated_by_part_id: Mapped[str | None] = mapped_column(String(255))  # Soft reference
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    # Set while the row is a delegated execution's unpublished draft: the sub-agent call that writes it.
    draft_owner_call_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # The agent call allowed to present (publish) the draft; NULL when that is the conversation root.
    draft_publisher_call_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # A draft revision of this published artifact; presenting it updates that artifact in place.
    draft_of_artifact_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # Content hash of the published artifact the draft revision was last based on.
    draft_base_content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    conversation = orm_relationship("Conversation")

    __table_args__ = (
        Index("idx_artifact_instances_conversation", "conversation_id"),
        Index("idx_artifact_instances_type", "artifact_type"),
        Index("idx_artifact_instances_created_at", "created_at"),
        Index(
            "idx_artifact_instances_draft_owner",
            "conversation_id",
            "draft_owner_call_id",
            postgresql_where=sa.text("draft_owner_call_id IS NOT NULL"),
        ),
        Index(
            "uq_artifact_instances_draft_revision",
            "draft_of_artifact_id",
            "draft_owner_call_id",
            unique=True,
            postgresql_where=sa.text("draft_of_artifact_id IS NOT NULL"),
        ),
        CheckConstraint(
            "(draft_owner_call_id IS NOT NULL OR draft_publisher_call_id IS NULL) "
            "AND (draft_of_artifact_id IS NULL) = (draft_base_content_hash IS NULL) "
            "AND (draft_of_artifact_id IS NULL OR draft_owner_call_id IS NOT NULL)",
            name="ck_artifact_instances_draft_shape",
        ),
    )


# Tool arguments, tool results, model text, and artifact payloads land in these
# rows verbatim, and Postgres rejects NUL in both text and jsonb.
for _model_output_model in (ConversationPart, ArtifactInstance, EvaluationCandidateAttempt, EvaluationJudgeAttempt):
    event.listen(_model_output_model, "before_insert", replace_nul_characters_in_row)
    event.listen(_model_output_model, "before_update", replace_nul_characters_in_row)


class LLMConfigurationModel(Base):
    """LLM configuration for API key management."""

    __tablename__ = "llm_configurations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, nullable=False)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)  # Enum handled by migration
    encrypted_api_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    key_source: Mapped[str] = mapped_column(
        String(50), nullable=False, server_default="platform"
    )  # Enum handled by migration
    model_preferences: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    allowed_models: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    key_last_four: Mapped[str | None] = mapped_column(String(16), nullable=True)
    key_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pricing_authorization: Mapped[str] = mapped_column(String(32), nullable=False, server_default="unconfigured")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("true"))
    created_by_user_id: Mapped[str] = mapped_column(String(255), nullable=False)  # Auth0 user ID string
    updated_by_user_id: Mapped[str] = mapped_column(String(255), nullable=False)  # Auth0 user ID string
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    @classmethod
    def live(cls) -> sa.ColumnElement[bool]:
        """The one liveness predicate: a configuration is live until deleted (``is_active`` mirrors it)."""
        return cls.deleted_at.is_(None)

    # Indexes
    __table_args__ = (
        Index(
            "ix_llm_configs_active",
            "is_active",
        ),
        # Migration 0467 also installs a trigger deriving is_active from deleted_at.
        CheckConstraint("is_active = (deleted_at IS NULL)", name="ck_llm_configurations_active_not_deleted"),
        CheckConstraint(
            "key_source::text = ANY (ARRAY['platform'::character varying, 'tenant'::character varying]::text[])",
            name="check_llm_key_source",
        ),
        CheckConstraint(
            "provider::text = ANY (ARRAY['openai'::character varying, 'anthropic'::character varying, "
            "'google'::character varying, 'xai'::character varying, 'bedrock'::character varying, "
            "'openrouter'::character varying]::text[])",
            name="check_llm_provider",
        ),
        CheckConstraint(
            "pricing_authorization IN ('unconfigured', 'standard_list', 'scope_bound')",
            name="ck_llm_configurations_pricing_authorization",
        ),
        Index("ix_llm_configs_provider", "provider"),
        Index("ix_llm_configs_deleted", "deleted_at"),
    )


class CustomApiIntegrationModel(Base):
    """Tenant-defined HTTP API integration metadata.

    The key and its connection-test state are a workspace connection under the
    ``custom_api:<uuid>`` provider id. Reviewed operations are projected
    into ordinary ``tools`` rows so ``agent_tools`` remains runtime authority.
    """

    __tablename__ = "custom_api_integrations"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    slug: Mapped[str] = mapped_column(String(63), nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    base_url: Mapped[str] = mapped_column(Text, nullable=False)
    auth_type: Mapped[str] = mapped_column(String(32), nullable=False)
    auth_header_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    auth_query_param: Mapped[str | None] = mapped_column(String(128), nullable=True)
    test_method: Mapped[str] = mapped_column(String(8), nullable=False, server_default="GET")
    test_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("true"))
    created_by_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    updated_by_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @classmethod
    def live(cls) -> sa.ColumnElement[bool]:
        """The one liveness predicate: an integration is live until deleted (``is_active`` mirrors it)."""
        return cls.deleted_at.is_(None)

    __table_args__ = (
        CheckConstraint("is_active = (deleted_at IS NULL)", name="ck_custom_api_integrations_active_not_deleted"),
        CheckConstraint("slug = btrim(slug) AND slug ~ '^[a-z][a-z0-9_]*$'", name="check_custom_api_slug"),
        CheckConstraint("btrim(display_name) <> ''", name="check_custom_api_display_name"),
        CheckConstraint("btrim(description) <> ''", name="check_custom_api_description"),
        CheckConstraint("btrim(base_url) <> ''", name="check_custom_api_base_url"),
        CheckConstraint(
            "auth_type IN ('api_key', 'bearer', 'api_key_query', 'none')", name="check_custom_api_auth_type"
        ),
        CheckConstraint(
            "(auth_type IN ('none', 'api_key_query') AND auth_header_name IS NULL) OR "
            "(auth_type = 'bearer' AND auth_header_name IS NOT NULL AND auth_header_name = 'Authorization') OR "
            "(auth_type = 'api_key' AND auth_header_name IS NOT NULL AND btrim(auth_header_name) <> '')",
            name="check_custom_api_auth_header",
        ),
        CheckConstraint("revision >= 1", name="check_custom_api_revision"),
        CheckConstraint("test_method IN ('GET', 'HEAD')", name="check_custom_api_test_method"),
        CheckConstraint(
            "(auth_type = 'api_key_query' AND auth_query_param IS NOT NULL AND btrim(auth_query_param) "
            "<> '') OR (auth_type <> 'api_key_query' AND auth_query_param IS NULL)",
            name="check_custom_api_auth_query",
        ),
        Index(
            "uq_custom_api_integrations_active_slug",
            "slug",
            unique=True,
            postgresql_where=sa.text("deleted_at IS NULL"),
        ),
        Index("ix_custom_api_integrations_active", "is_active"),
    )


class TenantMappingModel(Base):
    """Mapping from an external provider scope to an AgentFlow tenant."""

    __tablename__ = "tenant_mappings"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    external_scope_type: Mapped[str] = mapped_column(String(64), nullable=False)
    external_scope_id: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    agentflow_tenant: Mapped[str] = mapped_column(String(63), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "external_scope_type",
            "external_scope_id",
            name="uq_tenant_mappings_provider_external_scope",
        ),
        Index("ix_tenant_mappings_provider", "provider"),
        Index("ix_tenant_mappings_agentflow_tenant", "agentflow_tenant"),
    )


class ScopedConfigOverrideModel(Base):
    """Provider-scoped configuration override document for an arbitrary scope."""

    __tablename__ = "scoped_config_overrides"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    scope_type: Mapped[str] = mapped_column(String(64), nullable=False)
    scope_id: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    override_document: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    lock_version: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("1"))
    created_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "lock_version > 0",
            name="scoped_config_overrides_lock_version_check",
        ),
        CheckConstraint(
            "jsonb_typeof(override_document) = 'object'",
            name="check_scoped_config_overrides_document_object",
        ),
        UniqueConstraint(
            "provider",
            "scope_type",
            "scope_id",
            name="uq_scoped_config_overrides_provider_scope",
        ),
        Index("ix_scoped_config_overrides_provider", "provider"),
        Index("ix_scoped_config_overrides_updated", "updated_at"),
    )


class ScopedResourceBindingModel(Base):
    """Provider resource binding for an arbitrary scope."""

    __tablename__ = "scoped_resource_bindings"
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    scope_type: Mapped[str] = mapped_column(String(64), nullable=False)
    scope_id: Mapped[str] = mapped_column(String(255), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(255), nullable=False)
    binding_action: Mapped[str] = mapped_column(String(32), nullable=False, server_default="add")
    binding_document: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    inheritance_policy: Mapped[str] = mapped_column(String(64), nullable=False, server_default="inherit")
    included_external_scope_ids: Mapped[Any] = mapped_column(
        JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
    )
    excluded_external_scope_ids: Mapped[Any] = mapped_column(
        JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "binding_action IN ('add', 'remove', 'override')",
            name="check_scoped_resource_bindings_action",
        ),
        CheckConstraint(
            "jsonb_typeof(binding_document) = 'object'",
            name="check_scoped_resource_bindings_document_object",
        ),
        CheckConstraint(
            "jsonb_typeof(included_external_scope_ids) = 'array'",
            name="check_scoped_resource_bindings_included_array",
        ),
        CheckConstraint(
            "jsonb_typeof(excluded_external_scope_ids) = 'array'",
            name="check_scoped_resource_bindings_excluded_array",
        ),
        UniqueConstraint(
            "provider",
            "scope_type",
            "scope_id",
            "resource_type",
            "resource_id",
            name="uq_scoped_resource_bindings_provider_scope_resource",
        ),
        Index("ix_scoped_resource_bindings_scope", "provider", "scope_type", "scope_id"),
        Index("ix_scoped_resource_bindings_resource", "provider", "resource_type", "resource_id"),
        Index("ix_scoped_resource_bindings_inheritance_policy", "inheritance_policy"),
        Index(
            "ix_scoped_resource_bindings_catalog_receipts",
            "resource_type",
            "resource_id",
            postgresql_where=sa.text("binding_document @> '{\"scoped_creation\": true}'::jsonb"),
        ),
    )


# The tables below are intentionally mapped even where established runtime
# access remains parameterized raw SQL. They complete the declarative schema
# contract without changing query ownership or loading behavior.


class AdminAuditEvent(Base):
    """Immutable administrative mutation audit record."""

    __tablename__ = "admin_audit_events"

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    tenant_name: Mapped[str] = mapped_column(String(255), nullable=False)
    actor_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    actor_principal_type: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(128), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(255), nullable=False)
    before: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    after: Mapped[Any | None] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("idx_admin_audit_events_created_at", "created_at"),
        Index("idx_admin_audit_events_resource", "resource_type", "resource_id", "created_at"),
        Index("idx_admin_audit_events_action", "action", "created_at"),
    )


class AgentLabTracePhaseBlob(Base):
    """Content-addressed compressed Agent Lab trace phase payload."""

    __tablename__ = "agent_lab_trace_phase_blobs"

    hash: Mapped[bytes] = mapped_column(postgresql.BYTEA, primary_key=True)
    content: Mapped[bytes] = mapped_column(postgresql.BYTEA, nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "octet_length(hash) = 32",
            name="agent_lab_trace_phase_blobs_hash_check",
        ),
        CheckConstraint(
            "byte_size >= 0",
            name="agent_lab_trace_phase_blobs_byte_size_check",
        ),
    )


class AgentLabTracePhasePayload(Base):
    """Conversation-part pointer to a content-addressed trace phase blob."""

    __tablename__ = "agent_lab_trace_phase_payloads"

    part_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(
            "conversation_parts.id",
            ondelete="CASCADE",
            name="agent_lab_trace_phase_payloads_part_id_fkey",
        ),
        primary_key=True,
    )
    content_hash: Mapped[bytes] = mapped_column(
        postgresql.BYTEA,
        ForeignKey(
            "agent_lab_trace_phase_blobs.hash",
            name="agent_lab_trace_phase_payloads_content_hash_fkey",
        ),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (Index("agent_lab_trace_phase_payloads_content_hash_idx", "content_hash"),)


class BatchJob(Base):
    """Durable batch/background job header."""

    __tablename__ = "batch_jobs"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    created_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(50), nullable=False)
    total_items: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sa.text("0"))
    processed_items: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sa.text("0"))
    job_metadata: Mapped[Any | None] = mapped_column("metadata", JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    run_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claim_token: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid(), nullable=True)
    claim_generation: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False, server_default=sa.text("0"))
    claim_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claim_owner_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sa.text("0"))
    abandonment_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider_poll_token: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid(), nullable=True)
    provider_poll_generation: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False, server_default=sa.text("0"))
    provider_poll_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    provider_poll_owner_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider_poll_lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    provider_poll_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index(
            "idx_batch_jobs_queued_dispatch_priority",
            sa.text("(metadata ->> 'tenant_id'::text)"),
            sa.text(
                "(\nCASE\n    WHEN (metadata ->> 'operation'::text) = ANY "
                "(ARRAY['artifact_action_follow_up'::text, 'background_completion_follow_up'::text, "
                "'child_message_wake'::text, 'goal_check_now'::text, 'question_answer_follow_up'::text, "
                "'slack_turn'::text, 'teams_turn'::text]) THEN 0\n    ELSE 1\nEND)"
            ),
            "created_at",
            "id",
            postgresql_include=["run_after"],
            postgresql_where=sa.text("((status)::text = 'queued'::text)"),
        ),
        Index(
            "uq_batch_jobs_provider_batch_identity",
            sa.text("((metadata -> 'provider_batch'::text) ->> 'provider'::text)"),
            sa.text("((metadata -> 'provider_batch'::text) ->> 'provider_batch_id'::text)"),
            unique=True,
            postgresql_where=sa.text(
                "((((metadata -> 'provider_batch'::text) ->> 'provider'::text) IS NOT NULL) AND "
                "(((metadata -> 'provider_batch'::text) ->> 'provider_batch_id'::text) IS NOT NULL))"
            ),
        ),
        Index("idx_batch_jobs_status", "status"),
        Index("idx_batch_jobs_created_at", "created_at"),
        Index(
            "idx_teams_turn_pending_thread",
            sa.text("((metadata -> 'config'::text) ->> 'thread_id'::text)"),
            "created_at",
            "id",
            postgresql_where=sa.text("metadata->>'operation' = 'teams_turn' AND status IN ('queued', 'processing')"),
        ),
        Index(
            "idx_batch_jobs_processing_lease_expiry",
            "lease_expires_at",
            postgresql_where=sa.text("status = 'processing'"),
        ),
        Index(
            "idx_batch_jobs_delegated_children",
            sa.text("((metadata -> 'config'::text) ->> 'conversation_id'::text)"),
            sa.text("((metadata -> 'config'::text) ->> 'parent_call_id'::text)"),
            postgresql_where=sa.text("metadata->>'operation' IN ('sub_agent_async', 'tool_async')"),
        ),
        Index(
            "idx_batch_jobs_pending_root_wake",
            sa.text("((metadata -> 'config'::text) ->> 'conversation_id'::text)"),
            postgresql_where=sa.text(
                "status IN ('queued', 'processing') "
                "AND metadata->>'operation' IN ('background_completion_follow_up', 'child_message_wake')"
            ),
        ),
        Index(
            "idx_batch_jobs_agent_message_source",
            sa.text("((metadata -> 'config'::text) ->> 'source_conversation_id'::text)"),
            sa.text("((metadata -> 'config'::text) ->> 'source_call_id'::text)"),
            postgresql_where=sa.text("metadata->>'operation' = 'agent_message_wake'"),
        ),
        Index(
            "idx_batch_jobs_pending_agent_message",
            sa.text("((metadata -> 'config'::text) ->> 'conversation_id'::text)"),
            postgresql_where=sa.text(
                "metadata->>'operation' = 'agent_message_wake' AND status IN ('queued', 'processing')"
            ),
        ),
        CheckConstraint("failed_attempts >= 0", name="ck_batch_jobs_failed_attempts_non_negative"),
        CheckConstraint("claim_generation >= 0", name="ck_batch_jobs_claim_generation_non_negative"),
        CheckConstraint(
            "provider_poll_generation >= 0",
            name="ck_batch_jobs_provider_poll_generation_non_negative",
        ),
        CheckConstraint(
            "(provider_poll_token IS NULL AND provider_poll_started_at IS NULL "
            "AND provider_poll_owner_id IS NULL AND provider_poll_lease_expires_at IS NULL "
            "AND provider_poll_heartbeat_at IS NULL) OR "
            "(provider_poll_token IS NOT NULL AND provider_poll_started_at IS NOT NULL "
            "AND provider_poll_owner_id IS NOT NULL AND provider_poll_owner_id <> '' "
            "AND provider_poll_lease_expires_at IS NOT NULL AND provider_poll_heartbeat_at IS NOT NULL)",
            name="ck_batch_jobs_provider_poll_claim_complete",
        ),
        CheckConstraint(
            "(status = 'processing' AND claim_token IS NOT NULL AND claim_started_at IS NOT NULL "
            "AND claim_owner_id IS NOT NULL AND claim_owner_id <> '' "
            "AND lease_expires_at IS NOT NULL AND heartbeat_at IS NOT NULL) OR "
            "(status <> 'processing' AND claim_token IS NULL AND claim_started_at IS NULL "
            "AND lease_expires_at IS NULL AND heartbeat_at IS NULL)",
            name="ck_batch_jobs_processing_claim_complete",
        ),
        Index(
            "idx_batch_jobs_idempotency_key",
            sa.text("COALESCE(created_by_user_id, '')"),
            sa.text("COALESCE(metadata->>'tenant_id', '')"),
            sa.text("(metadata->>'idempotency_key')"),
            unique=True,
            postgresql_where=sa.text("metadata->>'idempotency_key' IS NOT NULL"),
        ),
        Index(
            "idx_batch_jobs_provider_poll_available",
            sa.text("(metadata->>'tenant_id')"),
            "provider_poll_lease_expires_at",
            "created_at",
            postgresql_where=sa.text("status = 'submitted' AND metadata ? 'provider_batch'"),
        ),
        Index(
            "idx_batch_jobs_tenant_status_created_at",
            sa.text("(metadata->>'tenant_id')"),
            "status",
            "created_at",
            postgresql_include=["run_after"],
        ),
        Index(
            "idx_batch_jobs_owner_tenant_created_at",
            "created_by_user_id",
            sa.text("(metadata->>'tenant_id')"),
            created_at.desc(),
        ),
        Index(
            "idx_batch_jobs_owner_tenant_operation_created_at",
            "created_by_user_id",
            sa.text("(metadata->>'tenant_id')"),
            sa.text("(metadata->>'operation')"),
            created_at.desc(),
        ),
    )


class BatchJobItem(Base):
    """One durable input/result row within a batch job."""

    __tablename__ = "batch_job_items"

    job_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("batch_jobs.id", ondelete="CASCADE", name="fk_batch_job_items_job"),
        primary_key=True,
    )
    item_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    item_data: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(50), nullable=False, server_default=sa.text("'pending'"))
    result: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (Index("idx_batch_job_items_job_status_item_index", "job_id", "status", "item_index"),)


class BrandProfile(Base):
    """Singleton structured brand profile for one tenant database."""

    __tablename__ = "brand_profile"

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    company_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    overview: Mapped[str | None] = mapped_column(Text, nullable=True)
    colors: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    color_blends: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    color_usage_rules: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    typography: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    hierarchy: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    social_links: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    company_links: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    hero_image_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    design_tokens: Mapped[Any] = mapped_column(
        JSONB,
        nullable=False,
        server_default=sa.text('\'{"radius_px":[],"spacing_px":[],"shadow_tokens":[]}\'::jsonb'),
    )
    updated_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CachedResult(Base):
    """Tenant-scoped durable tool-result cache entry."""

    __tablename__ = "cached_results"

    id: Mapped[str] = mapped_column(String(20), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(255), nullable=False)
    tool_call_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    tool_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    data: Mapped[Any] = mapped_column(JSONB, nullable=False)
    items_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=func.now()
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    tenant_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    __table_args__ = (
        Index("idx_cached_results_conversation", "conversation_id"),
        Index(
            "idx_cached_results_expires_at",
            "expires_at",
            postgresql_where=sa.text("expires_at IS NOT NULL"),
        ),
        Index("idx_cached_results_tenant_conversation", "tenant_id", "conversation_id"),
    )


class LLMRequestBlob(Base):
    """Content-addressed compressed LLM request material."""

    __tablename__ = "llm_request_blobs"

    hash: Mapped[bytes] = mapped_column(postgresql.BYTEA, primary_key=True)
    content: Mapped[bytes] = mapped_column(postgresql.BYTEA, nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PrincipalDisplayProfile(Base):
    """Display-only observations, isolated by tenant and verified scope partition."""

    __tablename__ = "principal_display_profiles"
    tenant_name: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    scope_partition_key: Mapped[str] = mapped_column(Text, primary_key=True)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    __table_args__ = (
        CheckConstraint(
            "display_name = btrim(display_name) AND length(display_name) BETWEEN 1 AND 512",
            name="principal_display_profiles_name",
        ),
        CheckConstraint("source IN ('verified_auth', 'historical_snapshot')", name="principal_display_profiles_source"),
    )


class RuntimeSessionGeneration(Base):
    """Atomic replay generation for one runtime principal session family."""

    __tablename__ = "runtime_session_generations"

    principal_key: Mapped[str] = mapped_column(Text, primary_key=True)
    session_family: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint("generation > 0", name="runtime_session_generations_generation_positive"),
        Index(
            "runtime_session_generations_expiry_idx",
            "expires_at",
            "principal_key",
            "session_family",
        ),
    )


class RuntimeSessionSnapshot(Base):
    """Immutable server-owned session context carrying its effective scoped policy.

    One row fences a session in two independent dimensions. The family
    generation rejects rotated or replayed tokens; the policy binding rejects
    tokens whose scoped policy has since been changed or revoked. Neither
    dimension implies the other, so both are validated on every load.
    """

    __tablename__ = "runtime_session_snapshots"

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    # Session-rotation fencing.
    principal_key: Mapped[str] = mapped_column(Text, nullable=False)
    session_family: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), nullable=False)
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    context_digest: Mapped[str] = mapped_column(Text, nullable=False)
    context_document: Mapped[Any] = mapped_column(JSONB, nullable=False)
    # Scoped-policy fencing.
    tenant_name: Mapped[str] = mapped_column(Text, nullable=False)
    principal_id: Mapped[str] = mapped_column(Text, nullable=False)
    principal_type: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    canonical_partition_key: Mapped[str] = mapped_column(Text, nullable=False)
    policy_revision: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), nullable=False)
    policy_digest: Mapped[str] = mapped_column(Text, nullable=False)
    scope_path: Mapped[Any] = mapped_column(JSONB, nullable=False)
    resource_keys: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("generation > 0", name="runtime_session_snapshots_generation_positive"),
        CheckConstraint("length(context_digest) = 64", name="runtime_session_snapshots_digest_length"),
        CheckConstraint(
            "jsonb_typeof(context_document) = 'object'",
            name="runtime_session_snapshots_context_object",
        ),
        CheckConstraint(
            "principal_type IN ('user', 'machine')",
            name="check_runtime_session_snapshots_principal_type",
        ),
        CheckConstraint("jsonb_typeof(scope_path) = 'array'", name="check_runtime_session_snapshots_path_array"),
        CheckConstraint(
            "jsonb_typeof(resource_keys) = 'array'",
            name="check_runtime_session_snapshots_resource_keys_array",
        ),
        ForeignKeyConstraint(
            ["principal_key", "session_family"],
            ["runtime_session_generations.principal_key", "runtime_session_generations.session_family"],
            name="runtime_session_snapshots_generation_fkey",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "principal_key",
            "session_family",
            "generation",
            name="runtime_session_snapshots_generation_unique",
        ),
        Index("runtime_session_snapshots_expiry_idx", "expires_at", "id"),
        Index(
            "runtime_session_snapshots_generation_idx",
            "principal_key",
            "session_family",
            "generation",
            "expires_at",
            postgresql_where=sa.text("revoked_at IS NULL"),
        ),
        # Descendant revocation goes through runtime_session_scope_members, a
        # narrow btree lookup, so this high-write table carries no GIN index.
        Index(
            "runtime_session_snapshots_active_partition_idx",
            "canonical_partition_key",
            "expires_at",
            postgresql_where=sa.text("revoked_at IS NULL"),
        ),
    )


class RuntimeSessionScopeMember(Base):
    """Normalized scope ancestry used to revoke affected runtime sessions."""

    __tablename__ = "runtime_session_scope_members"

    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        ForeignKey("runtime_session_snapshots.id", ondelete="CASCADE"),
        primary_key=True,
    )
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    scope_type: Mapped[str] = mapped_column(Text, nullable=False)
    scope_id: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint("position >= 0", name="runtime_session_scope_members_position_nonnegative"),
        Index(
            "runtime_session_scope_members_lookup_idx",
            "provider",
            "scope_type",
            "scope_id",
            "snapshot_id",
        ),
    )


class LLMRequestSnapshot(Base):
    """Assembled request snapshot linked by usage event key."""

    __tablename__ = "llm_request_snapshots"

    usage_event_key: Mapped[str] = mapped_column(Text, primary_key=True)
    call_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    system_hash: Mapped[bytes] = mapped_column(postgresql.BYTEA, nullable=False)
    tools_hash: Mapped[bytes | None] = mapped_column(postgresql.BYTEA, nullable=True)
    messages_hash: Mapped[bytes] = mapped_column(postgresql.BYTEA, nullable=False)
    provider_request_hash: Mapped[bytes | None] = mapped_column(
        postgresql.BYTEA, sa.ForeignKey("llm_request_blobs.hash"), nullable=True
    )
    capture_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    history_scope: Mapped[str | None] = mapped_column(Text, nullable=True)
    params: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    prompt_composition: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        Index(
            "llm_request_snapshots_composition_pending_idx",
            "created_at",
            "usage_event_key",
            postgresql_where=sa.text("prompt_composition IS NULL"),
        ),
        CheckConstraint(
            "history_scope IS NULL OR (history_scope = ANY (ARRAY['conversation'::text, 'delegated'::text]))",
            name="llm_request_snapshots_history_scope_check",
        ),
        Index(
            "llm_request_snapshots_call_id_idx",
            "call_id",
            postgresql_where=sa.text("call_id IS NOT NULL"),
        ),
        Index("llm_request_snapshots_created_idx", "created_at"),
        Index(
            "llm_request_snapshots_provider_hash_idx",
            "provider_request_hash",
            postgresql_where=sa.text("provider_request_hash IS NOT NULL"),
        ),
        Index("llm_request_snapshots_system_hash_idx", "system_hash"),
        Index(
            "llm_request_snapshots_tools_hash_idx",
            "tools_hash",
            postgresql_where=sa.text("tools_hash IS NOT NULL"),
        ),
    )


class BudgetSubject(Base):
    """Opaque provider-owned enforcement or attribution identity."""

    __tablename__ = "budget_subjects"

    subject_key: Mapped[str] = mapped_column(Text, primary_key=True)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    subject_type: Mapped[str] = mapped_column(Text, nullable=False)
    subject_id: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "provider <> '' AND provider = btrim(provider) AND subject_type <> '' AND subject_type = "
            "btrim(subject_type) AND subject_id <> '' AND subject_id = btrim(subject_id)",
            name="budget_subjects_identity_check",
        ),
        CheckConstraint(
            "length(subject_key) = 64",
            name="budget_subjects_key_check",
        ),
        UniqueConstraint("provider", "subject_type", "subject_id"),
    )


class BudgetDimensionSet(Base):
    """Canonical registered dimension tuple used by counters and rollups."""

    __tablename__ = "budget_dimension_sets"

    dimension_set_key: Mapped[str] = mapped_column(Text, primary_key=True)
    schema_version: Mapped[int] = mapped_column(sa.SmallInteger, nullable=False)
    dimensions: Mapped[Any] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "length(dimension_set_key) = 64 AND schema_version > 0 AND jsonb_typeof(dimensions) = 'object'",
            name="budget_dimension_sets_check",
        ),
    )


class BudgetDimensionSetMember(Base):
    """Typed member projection for indexed dimension reads."""

    __tablename__ = "budget_dimension_set_members"

    dimension_set_key: Mapped[str] = mapped_column(
        Text,
        ForeignKey("budget_dimension_sets.dimension_set_key", ondelete="CASCADE"),
        primary_key=True,
    )
    dimension_name: Mapped[str] = mapped_column(Text, primary_key=True)
    dimension_value: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "dimension_name <> '' AND dimension_name = btrim(dimension_name) AND dimension_value <> '' AND "
            "dimension_value = btrim(dimension_value)",
            name="budget_dimension_set_members_check",
        ),
    )


class BudgetReportingLineage(Base):
    """Immutable call-time reporting ancestry document."""

    __tablename__ = "budget_reporting_lineages"

    lineage_key: Mapped[str] = mapped_column(Text, primary_key=True)
    schema_version: Mapped[int] = mapped_column(sa.SmallInteger, nullable=False)
    lineage_document: Mapped[Any] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "length(lineage_key) = 64 AND schema_version > 0 AND jsonb_typeof(lineage_document) = 'array'",
            name="budget_reporting_lineages_check",
        ),
    )


class BudgetReportingLineageMember(Base):
    """Typed immutable lineage member used by entitlement-bound reports."""

    __tablename__ = "budget_reporting_lineage_members"

    lineage_key: Mapped[str] = mapped_column(
        Text,
        ForeignKey("budget_reporting_lineages.lineage_key", ondelete="CASCADE"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(sa.SmallInteger, primary_key=True)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    subject_type: Mapped[str] = mapped_column(Text, nullable=False)
    subject_id: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "ordinal >= 0 AND provider <> '' AND provider = btrim(provider) AND subject_type <> '' AND "
            "subject_type = btrim(subject_type) AND subject_id <> '' AND subject_id = btrim(subject_id)",
            name="budget_reporting_lineage_members_check",
        ),
    )


class BudgetPolicyVersion(Base):
    """Immutable provider-neutral budget policy document."""

    __tablename__ = "budget_policy_versions"

    policy_id: Mapped[str] = mapped_column(Text, primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    policy_document: Mapped[Any] = mapped_column(JSONB, nullable=False)
    policy_digest: Mapped[str] = mapped_column(Text, nullable=False)
    cap_override_known: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.false())
    cap_override_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric(20, 8), nullable=True)
    created_by_user_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "policy_id <> '' AND policy_id = btrim(policy_id) AND length(policy_id) <= 128 AND version > 0 "
            "AND length(policy_digest) = 64 AND jsonb_typeof(policy_document) = 'object'",
            name="budget_policy_versions_check",
        ),
        sa.CheckConstraint(
            "cap_override_usd IS NULL OR "
            "(cap_override_known AND cap_override_usd >= 0 AND cap_override_usd < 'Infinity'::numeric)",
            name="budget_policy_versions_cap_override_check",
        ),
    )


class BudgetPolicyActive(Base):
    """Optimistically locked pointer to an immutable policy version."""

    __tablename__ = "budget_policy_active"

    policy_id: Mapped[str] = mapped_column(Text, primary_key=True)
    active_version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    lock_version: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("1"))
    updated_by_user_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "active_version > 0 AND lock_version > 0",
            name="budget_policy_active_check",
        ),
        sa.ForeignKeyConstraint(
            ["policy_id", "active_version"],
            ["budget_policy_versions.policy_id", "budget_policy_versions.version"],
        ),
    )


class BudgetSchemaState(Base):
    """Fenced resumable activation state for one tenant database."""

    __tablename__ = "budget_schema_state"

    singleton_id: Mapped[int] = mapped_column(sa.SmallInteger, primary_key=True, server_default=sa.text("1"))
    state: Mapped[str] = mapped_column(Text, nullable=False)
    owner_generation: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("0"))
    compatible_writer_generation: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("0"))
    source_snapshot: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    source_cursor: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    stable_boundary: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    rows_captured: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("0"))
    rows_backfilled: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("0"))
    rows_replayed: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("0"))
    policy_digest: Mapped[str | None] = mapped_column(Text, nullable=True)
    reconciliation_digest: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_state: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(Text, nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "owner_generation >= 0 AND compatible_writer_generation >= 0 AND rows_captured >= 0 AND "
            "rows_backfilled >= 0 AND rows_replayed >= 0",
            name="budget_schema_state_counts_check",
        ),
        CheckConstraint(
            "singleton_id = 1",
            name="budget_schema_state_singleton_check",
        ),
        CheckConstraint(
            "state IN ( 'schema_ready', 'capture_ready', 'backfilling', 'catching_up', 'validating', "
            "'cutover_fenced', 'active', 'failed' )",
            name="budget_schema_state_value_check",
        ),
    )


class BudgetRedisState(Base):
    """PostgreSQL-authorized Redis admission epoch and recovery fence."""

    __tablename__ = "budget_redis_state"

    singleton_id: Mapped[int] = mapped_column(sa.SmallInteger, primary_key=True, server_default=sa.text("1"))
    redis_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("1"))
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default=sa.text("'recovering'"))
    recovery_generation: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("0"))
    recovery_digest: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "redis_epoch > 0 AND recovery_generation >= 0 AND state IN ('active', 'recovering', 'fenced') "
            "AND (recovery_digest IS NULL OR length(recovery_digest) = 64)",
            name="budget_redis_state_check",
        ),
        CheckConstraint(
            "singleton_id = 1",
            name="budget_redis_state_singleton_check",
        ),
    )


class BudgetProjectionCursor(Base):
    """Transactional keyset cursor for an asynchronous budget projection."""

    __tablename__ = "budget_projection_cursors"

    projection_name: Mapped[str] = mapped_column(Text, primary_key=True)
    cursor_created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa.text("'-infinity'::timestamp with time zone")
    )
    cursor_event_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        nullable=False,
        server_default=sa.text("'00000000-0000-0000-0000-000000000000'::uuid"),
    )
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("1"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "projection_name <> '' AND projection_name = btrim(projection_name) AND version > 0",
            name="budget_projection_cursors_check",
        ),
    )


class BudgetMonthlyBalance(Base):
    """Small authoritative monthly state updated only by refill and settlement folds."""

    __tablename__ = "budget_monthly_balances"

    period_start: Mapped[date] = mapped_column(sa.Date, primary_key=True)
    counter_key: Mapped[str] = mapped_column(Text, primary_key=True)
    subject_key: Mapped[str] = mapped_column(Text, ForeignKey("budget_subjects.subject_key"), nullable=False)
    counter_kind: Mapped[str] = mapped_column(Text, nullable=False)
    dimension_set_key: Mapped[str] = mapped_column(
        Text, ForeignKey("budget_dimension_sets.dimension_set_key"), nullable=False
    )
    monthly_cap_usd: Mapped[Decimal] = mapped_column(sa.Numeric(20, 8), nullable=False)
    policy_fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    counter_generation: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("1"))
    redis_recovery_generation: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("0"))
    published_redis_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("0"))
    committed_cost_usd: Mapped[Decimal] = mapped_column(sa.Numeric(), nullable=False, server_default=sa.text("0"))
    unsettled_reserved_usd: Mapped[Decimal] = mapped_column(
        sa.Numeric(20, 8), nullable=False, server_default=sa.text("0")
    )
    outstanding_granted_usd: Mapped[Decimal] = mapped_column(
        sa.Numeric(20, 8), nullable=False, server_default=sa.text("0")
    )
    retained_recovery_usd: Mapped[Decimal] = mapped_column(
        sa.Numeric(20, 8), nullable=False, server_default=sa.text("0")
    )
    settlement_watermark: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("0"))
    next_grant_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("1"))
    request_count: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("0"))
    over_limit: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.false())
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "length(counter_key) = 64 AND length(subject_key) = 64 AND length(dimension_set_key) = 64 AND "
            "length(policy_fingerprint) = 64 AND counter_kind <> '' AND counter_kind = btrim(counter_kind)",
            name="budget_monthly_balances_key_check",
        ),
        CheckConstraint(
            "monthly_cap_usd >= 0 AND committed_cost_usd >= 0 AND unsettled_reserved_usd >= 0 AND "
            "outstanding_granted_usd >= 0 AND retained_recovery_usd >= 0",
            name="budget_monthly_balances_money_check",
        ),
        CheckConstraint(
            "counter_generation > 0 AND redis_recovery_generation >= 0 AND published_redis_epoch >= 0 AND "
            "settlement_watermark >= 0 AND next_grant_sequence > 0 AND request_count >= 0 AND version > 0",
            name="budget_monthly_balances_state_check",
        ),
        Index("budget_monthly_balances_subject_period_idx", "subject_key", "period_start", "counter_kind"),
        Index(
            "budget_monthly_balances_recovery_generation_idx",
            "redis_recovery_generation",
            "period_start",
            "counter_key",
        ),
        Index(
            "budget_monthly_balances_published_epoch_idx",
            "published_redis_epoch",
            "period_start",
            "counter_key",
        ),
        Index(
            "budget_monthly_balances_retained_recovery_idx",
            "period_start",
            "counter_key",
            postgresql_where=sa.text("retained_recovery_usd > 0"),
        ),
    )


class BudgetLegacyCapture(Base):
    """Bounded transition queue for live legacy spend writes during activation."""

    __tablename__ = "budget_legacy_capture"

    capture_id: Mapped[int] = mapped_column(BigInteger, sa.Identity(always=True), primary_key=True)
    source_table: Mapped[str] = mapped_column(Text, nullable=False)
    source_id: Mapped[str] = mapped_column(Text, nullable=False)
    source_period_start: Mapped[date] = mapped_column(sa.Date, nullable=False)
    source_updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "source_table IN ('llm_usage_events', 'persistence_outbox') AND source_id <> '' AND source_id = "
            "btrim(source_id)",
            name="budget_legacy_capture_source_check",
        ),
        UniqueConstraint("source_table", "source_id"),
        Index(
            "budget_legacy_capture_pending_idx",
            "capture_id",
            postgresql_where=sa.text("processed_at IS NULL"),
        ),
    )


class BudgetCapacityGrant(Base):
    """Partitioned fenced transfer of durable capacity to one Redis epoch."""

    __tablename__ = "budget_capacity_grants"

    period_start: Mapped[date] = mapped_column(sa.Date, primary_key=True)
    grant_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
    )
    counter_key: Mapped[str] = mapped_column(Text, nullable=False)
    counter_generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    policy_fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    redis_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    refill_id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), nullable=False)
    grant_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    settlement_watermark: Mapped[int] = mapped_column(BigInteger, nullable=False)
    capacity_usd: Mapped[Decimal] = mapped_column(sa.Numeric(20, 8), nullable=False)
    reclaimed_capacity_usd: Mapped[Decimal] = mapped_column(
        sa.Numeric(20, 8), nullable=False, server_default=sa.text("0")
    )
    proof_digest: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default=sa.text("'issued'"))
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reclaimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "counter_generation > 0 AND redis_epoch > 0 AND grant_sequence > 0 AND settlement_watermark >= 0 "
            "AND capacity_usd >= 0 AND reclaimed_capacity_usd >= 0 AND reclaimed_capacity_usd <= "
            "capacity_usd AND length(policy_fingerprint) = 64 AND length(proof_digest) = 64 AND state IN "
            "('issued', 'applied', 'reclaimed', 'fenced')",
            name="budget_capacity_grants_check",
        ),
        sa.ForeignKeyConstraint(
            ["period_start", "counter_key"],
            ["budget_monthly_balances.period_start", "budget_monthly_balances.counter_key"],
        ),
        UniqueConstraint("period_start", "counter_key", "counter_generation", "redis_epoch", "grant_sequence"),
        UniqueConstraint("period_start", "counter_key", "counter_generation", "redis_epoch", "refill_id"),
        UniqueConstraint("period_start", "proof_digest"),
        Index(
            "budget_capacity_grants_recovery_idx",
            "period_start",
            "state",
            "expires_at",
            "grant_id",
            postgresql_where=sa.text("state IN ('issued', 'applied')"),
        ),
        Index(
            "budget_capacity_grants_epoch_recovery_idx",
            "redis_epoch",
            "period_start",
            "grant_id",
            postgresql_where=sa.text("state IN ('issued', 'applied')"),
        ),
        {"postgresql_partition_by": "RANGE (period_start)"},
    )


class BudgetOperation(Base):
    """Partitioned append-oriented pre-provider and settlement journal."""

    __tablename__ = "budget_operations"

    period_start: Mapped[date] = mapped_column(sa.Date, primary_key=True)
    operation_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
    )
    event_key: Mapped[str] = mapped_column(Text, nullable=False)
    tenant_shard_key: Mapped[str] = mapped_column(Text, nullable=False)
    subject_key: Mapped[str] = mapped_column(Text, ForeignKey("budget_subjects.subject_key"), nullable=False)
    attribution_subject_key: Mapped[str] = mapped_column(
        Text, ForeignKey("budget_subjects.subject_key"), nullable=False
    )
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default=sa.text("'planned'"))
    policy_id: Mapped[str] = mapped_column(Text, nullable=False)
    policy_version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    policy_digest: Mapped[str] = mapped_column(Text, nullable=False)
    pricing_version: Mapped[str] = mapped_column(Text, nullable=False)
    redis_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reservation_token: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), nullable=False)
    attempt_snapshot: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    reserved_cost_usd: Mapped[Decimal] = mapped_column(sa.Numeric(20, 8), nullable=False)
    actual_cost_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric(), nullable=True)
    actual_over_reserve: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.false())
    outcome_certainty: Mapped[str] = mapped_column(Text, nullable=False, server_default=sa.text("'not_invoked'"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    provider_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "length(tenant_shard_key) = 64 AND length(policy_digest) = 64 AND policy_id <> '' AND policy_id "
            "= btrim(policy_id) AND policy_version > 0 AND pricing_version <> '' AND pricing_version = "
            "btrim(pricing_version) AND redis_epoch > 0 AND reserved_cost_usd >= 0 AND (attempt_snapshot IS "
            "NULL OR jsonb_typeof(attempt_snapshot) = 'object') AND (actual_cost_usd IS NULL OR "
            "actual_cost_usd >= 0) AND state IN ('planned', 'reserved', 'settled', 'proven_no_spend', "
            "'recovery_required') AND outcome_certainty IN ('not_invoked', 'billable', 'proven_no_spend', "
            "'uncertain')",
            name="budget_operations_check",
        ),
        UniqueConstraint("period_start", "event_key"),
        UniqueConstraint("period_start", "reservation_token"),
        Index(
            "budget_operations_recovery_idx",
            "period_start",
            "expires_at",
            "operation_id",
            postgresql_where=sa.text("state IN ('planned', 'reserved', 'recovery_required')"),
        ),
        {"postgresql_partition_by": "RANGE (period_start)"},
    )


class BudgetOperationCounter(Base):
    """Partition-aware reservation allocation for one operation counter."""

    __tablename__ = "budget_operation_counters"

    period_start: Mapped[date] = mapped_column(sa.Date, primary_key=True)
    operation_id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    counter_key: Mapped[str] = mapped_column(Text, primary_key=True)
    counter_generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    redis_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    grant_sequence_watermark: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reservation_digest: Mapped[str] = mapped_column(Text, nullable=False)
    reserved_cost_usd: Mapped[Decimal] = mapped_column(sa.Numeric(20, 8), nullable=False)
    actual_cost_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric(), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "length(counter_key) = 64 AND length(reservation_digest) = 64 AND counter_generation > 0 AND "
            "redis_epoch > 0 AND grant_sequence_watermark >= 0 AND reserved_cost_usd >= 0 AND "
            "(actual_cost_usd IS NULL OR actual_cost_usd >= 0)",
            name="budget_operation_counters_check",
        ),
        sa.ForeignKeyConstraint(
            ["period_start", "operation_id"],
            ["budget_operations.period_start", "budget_operations.operation_id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["period_start", "counter_key"],
            ["budget_monthly_balances.period_start", "budget_monthly_balances.counter_key"],
        ),
        Index(
            "budget_operation_counters_reconcile_idx",
            "period_start",
            "counter_key",
            "counter_generation",
            "operation_id",
        ),
        {"postgresql_partition_by": "RANGE (period_start)"},
    )


class BudgetCounterEvent(Base):
    """Partitioned append-only reservation and settlement transition."""

    __tablename__ = "budget_counter_events"

    period_start: Mapped[date] = mapped_column(sa.Date, primary_key=True)
    event_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
    )
    settlement_sequence: Mapped[int] = mapped_column(BigInteger, sa.Identity(always=True), nullable=False)
    operation_id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), nullable=False)
    counter_key: Mapped[str] = mapped_column(Text, nullable=False)
    redis_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    counter_generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    event_kind: Mapped[str] = mapped_column(Text, nullable=False)
    reserved_cost_usd: Mapped[Decimal] = mapped_column(sa.Numeric(20, 8), nullable=False)
    actual_cost_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric(), nullable=True)
    redis_capacity_returned: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "redis_epoch > 0 AND counter_generation > 0 AND reserved_cost_usd >= 0 AND (actual_cost_usd IS "
            "NULL OR actual_cost_usd >= 0) AND event_kind IN ('reserved', 'settled', 'released', "
            "'recovery_required', 'correction')",
            name="budget_counter_events_check",
        ),
        sa.ForeignKeyConstraint(
            ["period_start", "operation_id", "counter_key"],
            [
                "budget_operation_counters.period_start",
                "budget_operation_counters.operation_id",
                "budget_operation_counters.counter_key",
            ],
            ondelete="CASCADE",
        ),
        UniqueConstraint("period_start", "operation_id", "counter_key", "event_kind"),
        Index(
            "budget_counter_events_watermark_idx",
            "period_start",
            "counter_key",
            "counter_generation",
            "settlement_sequence",
        ),
        {"postgresql_partition_by": "RANGE (period_start)"},
    )


class UsageDailyRollup(Base):
    """Partitioned rebuildable daily reporting projection."""

    __tablename__ = "usage_daily_rollups"

    usage_day: Mapped[date] = mapped_column(sa.Date, primary_key=True)
    rollup_schema: Mapped[str] = mapped_column(Text, primary_key=True)
    lineage_key: Mapped[str] = mapped_column(
        Text, ForeignKey("budget_reporting_lineages.lineage_key"), primary_key=True
    )
    subject_key: Mapped[str] = mapped_column(Text, ForeignKey("budget_subjects.subject_key"), primary_key=True)
    attribution_subject_key: Mapped[str] = mapped_column(
        Text, ForeignKey("budget_subjects.subject_key"), primary_key=True
    )
    dimension_set_key: Mapped[str] = mapped_column(
        Text, ForeignKey("budget_dimension_sets.dimension_set_key"), primary_key=True
    )
    total_cost_usd: Mapped[Decimal] = mapped_column(sa.Numeric(), nullable=False, server_default=sa.text("0"))
    embedding_cost_usd: Mapped[Decimal] = mapped_column(sa.Numeric(), nullable=False, server_default=sa.text("0"))
    input_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("0"))
    output_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("0"))
    cached_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("0"))
    cache_write_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("0"))
    reasoning_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("0"))
    request_count: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("0"))
    source_event_count: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("0"))
    source_cost_digest: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "total_cost_usd >= 0 AND embedding_cost_usd >= 0 AND input_tokens >= 0 AND output_tokens >= 0 "
            "AND cached_tokens >= 0 AND cache_write_tokens >= 0 AND reasoning_tokens >= 0 AND request_count "
            ">= 0 AND source_event_count >= 0 AND (source_cost_digest IS NULL OR length(source_cost_digest) "
            "= 64)",
            name="usage_daily_rollups_values_check",
        ),
        Index(
            "usage_daily_rollups_subject_day_idx",
            "subject_key",
            "usage_day",
            "rollup_schema",
            "attribution_subject_key",
        ),
        Index(
            "usage_daily_rollups_attribution_day_idx",
            "attribution_subject_key",
            "usage_day",
            "rollup_schema",
            "lineage_key",
        ),
        {"postgresql_partition_by": "RANGE (usage_day)"},
    )


class UsageRollupEvent(Base):
    """Idempotency marker for one event-to-rollup projection."""

    __tablename__ = "usage_rollup_events"

    usage_day: Mapped[date] = mapped_column(sa.Date, primary_key=True)
    usage_event_key: Mapped[str] = mapped_column(Text, primary_key=True)
    rollup_schema: Mapped[str] = mapped_column(Text, primary_key=True)
    dimension_set_key: Mapped[str] = mapped_column(Text, primary_key=True)
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = ({"postgresql_partition_by": "RANGE (usage_day)"},)


class LLMUsageEvent(Base):
    """Per-call token, pricing, latency, and outcome accounting event."""

    __tablename__ = "llm_usage_events"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    tenant_name: Mapped[str] = mapped_column(Text, nullable=False)
    provider_attempt_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        ForeignKey(
            "provider_attempt_evidence.attempt_id",
            name="llm_usage_events_provider_attempt_fk",
            ondelete="RESTRICT",
            use_alter=True,
        ),
        nullable=True,
    )
    user_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    principal_type: Mapped[str] = mapped_column(Text, nullable=False)
    agent_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    agent_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    conversation_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    call_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    model_name: Mapped[str] = mapped_column(Text, nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sa.text("0"))
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sa.text("0"))
    cached_tokens: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sa.text("0"))
    cache_write_tokens: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sa.text("0"))
    reasoning_tokens: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sa.text("0"))
    input_cost_usd: Mapped[Decimal] = mapped_column(sa.Numeric(), nullable=False, server_default=sa.text("0"))
    output_cost_usd: Mapped[Decimal] = mapped_column(sa.Numeric(), nullable=False, server_default=sa.text("0"))
    cached_cost_usd: Mapped[Decimal] = mapped_column(sa.Numeric(), nullable=False, server_default=sa.text("0"))
    cache_write_cost_usd: Mapped[Decimal] = mapped_column(sa.Numeric(), nullable=False, server_default=sa.text("0"))
    total_cost_usd: Mapped[Decimal] = mapped_column(sa.Numeric(), nullable=False, server_default=sa.text("0"))
    pricing_version: Mapped[str] = mapped_column(Text, nullable=False)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("false"))
    error_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    event_metadata: Mapped[Any] = mapped_column(
        "metadata", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
    )
    usage_event_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    pricing_basis: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    budget_provider: Mapped[str | None] = mapped_column(Text, nullable=True)
    budget_subject_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    budget_subject_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    budget_subject_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    attribution_provider: Mapped[str | None] = mapped_column(Text, nullable=True)
    attribution_subject_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    attribution_subject_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    attribution_subject_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    budget_period_start: Mapped[date | None] = mapped_column(sa.Date, nullable=True)
    budget_policy_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    budget_policy_version: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    budget_policy_digest: Mapped[str | None] = mapped_column(Text, nullable=True)
    budget_operation_id: Mapped[uuid.UUID | None] = mapped_column(postgresql.UUID(as_uuid=True), nullable=True)
    budget_reporting_lineage: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    budget_context_snapshot: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    requested_model_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_model_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    served_model_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    operation_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    service_tier: Mapped[str | None] = mapped_column(Text, nullable=True)
    accounting_contract_version: Mapped[int | None] = mapped_column(sa.SmallInteger, nullable=True)
    usage_event_digest: Mapped[str | None] = mapped_column(Text, nullable=True)
    billable_line_items: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    charge_source: Mapped[str | None] = mapped_column(Text, nullable=True)
    charge_currency: Mapped[str | None] = mapped_column(Text, nullable=True)
    charge_digest: Mapped[str | None] = mapped_column(Text, nullable=True)
    charge_source_reference: Mapped[str | None] = mapped_column(Text, nullable=True)
    installation_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    billing_scope_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    credential_version_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    rate_card_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    price_snapshot: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    price_snapshot_digest: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index(
            "idx_llm_usage_reporting",
            "tenant_name",
            "created_at",
            postgresql_include=[
                "id",
                "user_id",
                "principal_type",
                "agent_id",
                "agent_name",
                "provider",
                "model_name",
                "input_tokens",
                "output_tokens",
                "cached_tokens",
                "cache_write_tokens",
                "reasoning_tokens",
                "duration_ms",
                "success",
                "accounting_contract_version",
                "total_cost_usd",
            ],
        ),
        Index(
            "idx_llm_usage_embedding_events",
            "tenant_name",
            "created_at",
            "id",
            postgresql_where=sa.text("COALESCE(metadata ->> 'operation', '') = 'embedding'"),
        ),
        Index(
            "llm_usage_events_model_cursor_idx",
            "model_name",
            sa.column("created_at").desc(),
            sa.column("id").desc(),
        ),
        Index(
            "llm_usage_events_provider_cursor_idx",
            "provider",
            sa.column("created_at").desc(),
            sa.column("id").desc(),
        ),
        Index(
            "llm_usage_events_attempt_idx",
            "provider_attempt_id",
            postgresql_where=sa.text("provider_attempt_id IS NOT NULL"),
        ),
        Index(
            "llm_usage_events_legacy_month_idx",
            "tenant_name",
            sa.text(
                "(COALESCE(budget_period_start, date_trunc('month'::text, (created_at AT TIME ZONE "
                "'UTC'::text))::date))"
            ),
            "budget_subject_key",
            postgresql_include=[
                "id",
                "total_cost_usd",
                "provider_attempt_id",
                "budget_period_start",
                "created_at",
                "user_id",
                "principal_type",
            ],
        ),
        ForeignKeyConstraint(
            ["budget_period_start", "budget_operation_id"],
            ["budget_operations.period_start", "budget_operations.operation_id"],
            name="llm_usage_events_budget_operation_fkey",
        ),
        CheckConstraint(
            "budget_operation_id IS NULL OR budget_period_start IS NOT NULL",
            name="llm_usage_events_budget_operation_period_check",
        ),
        CheckConstraint(
            "conversation_id IS NULL OR (conversation_id <> '' AND conversation_id = btrim(conversation_id))",
            name="check_llm_usage_events_conversation_id",
        ),
        CheckConstraint(
            """
            COALESCE((
                accounting_contract_version = 1
                AND usage_event_digest ~ '^[0-9a-f]{64}$'
                AND (
                    (
                        success IS FALSE
                        AND billable_line_items IS NULL
                        AND charge_source IS NULL
                        AND charge_currency IS NULL
                        AND charge_digest IS NULL
                        AND charge_source_reference IS NULL
                        AND installation_id IS NULL
                        AND billing_scope_id IS NULL
                        AND credential_version_id IS NULL
                        AND rate_card_id IS NULL
                        AND (
                            (price_snapshot IS NULL AND price_snapshot_digest IS NULL)
                            OR (
                                jsonb_typeof(price_snapshot) = 'object'
                                AND price_snapshot->>'schema' = 'agentflow.attempt_price_snapshot.v1'
                                AND price_snapshot->>'currency' = 'USD'
                                AND price_snapshot->>'provider' = provider
                                AND price_snapshot->>'model_name' = model_name
                                AND price_snapshot->>'source_reference' <> ''
                                AND price_snapshot->>'digest' = price_snapshot_digest
                                AND price_snapshot_digest ~ '^[0-9a-f]{64}$'
                                AND jsonb_typeof(price_snapshot->'rates') = 'array'
                                AND jsonb_array_length(price_snapshot->'rates') > 0
                            )
                        )
                        AND input_cost_usd = 0
                        AND output_cost_usd = 0
                        AND cached_cost_usd = 0
                        AND cache_write_cost_usd = 0
                        AND total_cost_usd = 0
                    )
                    OR (
                        jsonb_typeof(billable_line_items) = 'array'
                        AND jsonb_array_length(billable_line_items) > 0
                        AND charge_source IN ('rate_card', 'provider_receipt', 'estimated_ceiling')
                        AND charge_currency = 'USD'
                        AND charge_digest ~ '^[0-9a-f]{64}$'
                        AND charge_source_reference IS NOT NULL
                        AND charge_source_reference <> ''
                        AND charge_source_reference = btrim(charge_source_reference)
                        AND (installation_id IS NULL OR (
                            installation_id <> '' AND installation_id = btrim(installation_id)
                        ))
                        AND billing_scope_id IS NOT NULL
                        AND billing_scope_id <> ''
                        AND billing_scope_id = btrim(billing_scope_id)
                        AND credential_version_id IS NOT NULL
                        AND credential_version_id <> ''
                        AND credential_version_id = btrim(credential_version_id)
                        AND (
                            (price_snapshot IS NULL AND price_snapshot_digest IS NULL)
                            OR (
                                jsonb_typeof(price_snapshot) = 'object'
                                AND price_snapshot->>'schema' = 'agentflow.attempt_price_snapshot.v1'
                                AND price_snapshot->>'currency' = 'USD'
                                AND price_snapshot->>'provider' = provider
                                AND price_snapshot->>'model_name' = model_name
                                AND price_snapshot->>'source_reference' <> ''
                                AND price_snapshot->>'digest' = price_snapshot_digest
                                AND price_snapshot_digest ~ '^[0-9a-f]{64}$'
                                AND jsonb_typeof(price_snapshot->'rates') = 'array'
                                AND jsonb_array_length(price_snapshot->'rates') > 0
                            )
                        )
                        AND (
                            (
                                charge_source IN ('rate_card', 'estimated_ceiling')
                                AND input_cost_usd + output_cost_usd + cached_cost_usd + cache_write_cost_usd
                                    = total_cost_usd
                                AND (
                                    (
                                        rate_card_id IS NOT NULL
                                        AND rate_card_id <> ''
                                        AND rate_card_id = btrim(rate_card_id)
                                        AND rate_card_id = charge_source_reference
                                    )
                                    OR (
                                        price_snapshot IS NOT NULL
                                        AND price_snapshot->>'source_reference' = charge_source_reference
                                    )
                                )
                            )
                            OR (
                                (
                                    charge_source = 'provider_receipt'
                                    OR (
                                        charge_source = 'estimated_ceiling'
                                        AND (
                                            price_snapshot IS NULL
                                            OR (
                                                total_cost_usd = (price_snapshot->>'ceiling_usd')::numeric
                                                AND charge_source_reference =
                                                    'attempt_price_snapshot:' || price_snapshot_digest
                                            )
                                        )
                                    )
                                )
                                AND input_cost_usd = 0
                                AND output_cost_usd = 0
                                AND cached_cost_usd = 0
                                AND cache_write_cost_usd = 0
                                AND rate_card_id IS NULL
                            )
                        )
                    )
                )
            ), FALSE)
            """,
            name="llm_usage_events_execution_charge_envelope_check",
        ),
        Index(
            "llm_usage_events_user_created_idx",
            "user_id",
            sa.column("created_at").desc(),
            sa.column("id").desc(),
            postgresql_where=sa.text("user_id IS NOT NULL"),
        ),
        Index(
            "llm_usage_events_agent_created_idx",
            "agent_id",
            sa.column("created_at").desc(),
            sa.column("id").desc(),
            postgresql_where=sa.text("agent_id IS NOT NULL"),
        ),
        Index(
            "llm_usage_events_event_key_idx",
            "usage_event_key",
            unique=True,
            postgresql_where=sa.text("usage_event_key IS NOT NULL"),
        ),
        Index("llm_usage_events_admin_cursor_idx", "created_at", "id"),
        Index(
            "llm_usage_events_final_call_idx",
            "conversation_id",
            "call_id",
            sa.column("created_at").desc(),
            postgresql_include=("usage_event_key", "agent_id"),
            postgresql_where=sa.text("success IS TRUE"),
        ),
        Index(
            "llm_usage_events_conversation_contract_idx",
            "conversation_id",
            "accounting_contract_version",
            postgresql_include=("total_cost_usd", "id"),
            postgresql_where=sa.text("conversation_id IS NOT NULL"),
        ),
        Index(
            "llm_usage_events_subject_cursor_idx",
            "budget_subject_key",
            "created_at",
            "id",
            postgresql_where=sa.text("budget_subject_key IS NOT NULL"),
        ),
        Index(
            "llm_usage_events_attribution_cursor_idx",
            "attribution_subject_key",
            "created_at",
            "id",
            postgresql_where=sa.text("attribution_subject_key IS NOT NULL"),
        ),
        Index(
            "llm_usage_events_resolved_model_cursor_idx",
            "resolved_model_name",
            "created_at",
            "id",
            postgresql_where=sa.text("resolved_model_name IS NOT NULL"),
        ),
        Index(
            "llm_usage_events_budget_operation_idx",
            "budget_period_start",
            "budget_operation_id",
            unique=True,
            postgresql_where=sa.text("budget_operation_id IS NOT NULL"),
        ),
        Index("llm_usage_events_provider_model_cursor_idx", "provider", "model_name", "created_at", "id"),
        Index("llm_usage_events_created_brin_idx", "created_at", postgresql_using="brin"),
        Index(
            "llm_usage_events_budget_activation_idx",
            "created_at",
            "id",
            postgresql_where=sa.text("budget_subject_key IS NULL"),
        ),
    )


class LLMUsageAdjustment(Base):
    """Append-only correction linked to one immutable usage event."""

    __tablename__ = "llm_usage_adjustments"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    adjustment_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    usage_event_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        ForeignKey("llm_usage_events.id", name="llm_usage_adjustments_usage_event_fkey", ondelete="RESTRICT"),
        nullable=False,
    )
    amount_usd: Mapped[Decimal] = mapped_column(sa.Numeric(), nullable=False)
    currency: Mapped[str] = mapped_column(Text, nullable=False)
    actor_id: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    event_metadata: Mapped[Any] = mapped_column(
        "metadata", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
    )
    adjustment_digest: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint("amount_usd <> 0", name="llm_usage_adjustments_nonzero_amount_check"),
        CheckConstraint("currency = 'USD'", name="llm_usage_adjustments_currency_check"),
        CheckConstraint(
            "actor_id <> '' AND actor_id = btrim(actor_id) AND reason <> '' AND reason = btrim(reason)",
            name="llm_usage_adjustments_actor_reason_check",
        ),
        CheckConstraint(
            "adjustment_digest ~ '^[0-9a-f]{64}$'",
            name="llm_usage_adjustments_digest_check",
        ),
        Index("llm_usage_adjustments_event_created_idx", "usage_event_id", "created_at", "id"),
    )


class TenantMonthSpend(Base):
    """Trigger-maintained month-to-date LLM spend per tenant month and principal.

    Written only by ``apply_tenant_month_spend`` in the same transaction as the
    ``llm_usage_events`` insert that produced it. ``user_id`` is part of the key
    and therefore not nullable: ledger rows with no attributed principal
    accumulate under the empty-string bucket, which a resolved principal id can
    never collide with. ``principal_type`` is keyed too so the admin enforcement
    diagnostics can break spend down without going back to the ledger.
    """

    __tablename__ = "tenant_month_spend"

    tenant_name: Mapped[str] = mapped_column(Text, primary_key=True)
    month: Mapped[date] = mapped_column(sa.Date, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_type: Mapped[str] = mapped_column(Text, primary_key=True)
    total_cost_usd: Mapped[Decimal] = mapped_column(sa.Numeric(20, 8), nullable=False, server_default=sa.text("0"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "EXTRACT(DAY FROM month) = 1",
            name="check_tenant_month_spend_month_is_first_of_month",
        ),
        CheckConstraint(
            "total_cost_usd >= 0",
            name="check_tenant_month_spend_total_cost_non_negative",
        ),
    )


class LegacyUsageOutboxArchive(Base):
    """Historical receipts excluded from accounting by migration 0230, not replayable jobs."""

    __tablename__ = "legacy_usage_outbox_archive"

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    archived_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    source_row: Mapped[Any] = mapped_column(JSONB, nullable=False)


class LegacyEstimateConflictArchive(Base):
    """Fixed historical synthetic-estimate conflicts; evidence only, never replayed."""

    __tablename__ = "legacy_estimate_conflict_archive"

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    archived_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    source_row: Mapped[Any] = mapped_column(JSONB, nullable=False)
    durable_row: Mapped[Any] = mapped_column(JSONB, nullable=False)


class PersistenceOutbox(Base):
    """Durable retry intent for asynchronous persistence handlers."""

    __tablename__ = "persistence_outbox"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    handler: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[Any] = mapped_column(JSONB, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sa.text("0"))
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    next_retry_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    usage_event_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    usage_tenant_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    usage_user_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    usage_principal_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    usage_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    usage_total_cost_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric(), nullable=True)
    usage_budget_period_start: Mapped[date | None] = mapped_column(sa.Date, nullable=True)
    usage_budget_subject_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    usage_attribution_subject_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    usage_budget_operation_id: Mapped[uuid.UUID | None] = mapped_column(postgresql.UUID(as_uuid=True), nullable=True)
    usage_budget_event_key: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index(
            "idx_persistence_outbox_financial_projection",
            "next_retry_at",
            postgresql_where=sa.text(
                "(handler = ANY (ARRAY['record_llm_usage'::text, 'record_llm_request_snapshot'::text, "
                "'release_llm_budget_reservations'::text]))"
            ),
        ),
        Index("idx_persistence_outbox_next_retry", "next_retry_at"),
        Index(
            "persistence_outbox_parked_id_idx", "id", postgresql_where=sa.text("next_retry_at='infinity'::timestamptz")
        ),
        Index(
            "idx_persistence_outbox_pending_root_wake",
            sa.text("(payload->>'conversation_id')"),
            postgresql_where=sa.text(
                "handler IN ('trigger_background_follow_up', 'trigger_child_message_wake') "
                "AND next_retry_at < 'infinity'::timestamptz"
            ),
        ),
        Index(
            "persistence_outbox_usage_pending_idx",
            "usage_created_at",
            "usage_user_id",
            postgresql_include=("usage_event_key", "usage_principal_type", "usage_total_cost_usd"),
            postgresql_where=sa.text("handler = 'record_llm_usage' AND usage_event_key IS NOT NULL"),
        ),
        Index(
            "uq_persistence_outbox_usage_event",
            "handler",
            "usage_tenant_name",
            "usage_event_key",
            unique=True,
            postgresql_where=sa.text("handler = 'record_llm_usage' AND usage_event_key IS NOT NULL"),
        ),
        Index(
            "persistence_outbox_budget_recovery_idx",
            "usage_budget_period_start",
            "usage_budget_operation_id",
            "created_at",
            postgresql_where=sa.text("handler = 'record_llm_usage' AND usage_budget_operation_id IS NOT NULL"),
        ),
        Index(
            "persistence_outbox_budget_activation_idx",
            "created_at",
            "id",
            postgresql_where=sa.text("handler = 'record_llm_usage' AND usage_budget_subject_key IS NULL"),
        ),
    )


class BudgetWarningDelivery(Base):
    """Viewer-scoped budget warning projections attached to completed turns."""

    __tablename__ = "budget_warning_deliveries"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    conversation_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    assistant_part_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("conversation_parts.id", ondelete="CASCADE"),
        nullable=False,
    )
    root_call_id: Mapped[str] = mapped_column(String(255), nullable=False)
    scope: Mapped[str] = mapped_column(Text, nullable=False)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    remaining_percent: Mapped[Decimal] = mapped_column(sa.Numeric(5, 1), nullable=False)
    period_resets_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint("scope IN ('user', 'tenant')", name="check_budget_warning_delivery_scope"),
        CheckConstraint(
            "remaining_percent > 0 AND remaining_percent <= 100",
            name="check_budget_warning_remaining_percent",
        ),
        UniqueConstraint(
            "user_id",
            "scope",
            "period_start",
            name="uq_budget_warning_delivery_user_scope_period",
        ),
        Index(
            "idx_budget_warning_deliveries_viewer_conversation",
            "user_id",
            "conversation_id",
            "assistant_part_id",
        ),
        Index(
            "idx_budget_warning_deliveries_viewer_root_call",
            "user_id",
            "conversation_id",
            "root_call_id",
        ),
    )


class ScheduledJob(Base):
    """Canonical recurring job configuration for one tenant."""

    __tablename__ = "scheduled_jobs"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    tenant_id: Mapped[str] = mapped_column(String(255), nullable=False)
    job_type: Mapped[str] = mapped_column(String(255), nullable=False)
    schedule: Mapped[str] = mapped_column(String(255), nullable=False)
    timezone: Mapped[str] = mapped_column(String(100), nullable=False, server_default=sa.text("'UTC'"))
    config_json: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.text("true"))
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("tenant_id", "job_type", name="uq_scheduled_jobs_tenant_id_job_type"),
        Index("idx_scheduled_jobs_tenant_id", "tenant_id"),
        Index("idx_scheduled_jobs_active_next", "active", "next_run_at"),
    )


class ScheduledJobExecution(Base):
    """Idempotent execution record for one scheduled job occurrence."""

    __tablename__ = "scheduled_job_executions"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    job_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        ForeignKey(
            "scheduled_jobs.id",
            ondelete="CASCADE",
            name="scheduled_job_executions_job_id_fkey",
        ),
        nullable=False,
    )
    tenant_id: Mapped[str] = mapped_column(String(255), nullable=False)
    execution_key: Mapped[str] = mapped_column(String(500), nullable=False)
    status: Mapped[str] = mapped_column(String(50), nullable=False, server_default=sa.text("'queued'"))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_json: Mapped[Any | None] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        UniqueConstraint("execution_key", name="scheduled_job_executions_execution_key_key"),
        Index("idx_scheduled_job_executions_tenant_id", "tenant_id"),
        Index(
            "idx_scheduled_job_executions_active_started",
            "tenant_id",
            "status",
            "started_at",
            postgresql_where=sa.text("status IN ('queued', 'running')"),
        ),
    )


class ConversationTopicSettings(Base):
    __tablename__ = "conversation_topic_settings"
    singleton: Mapped[bool] = mapped_column(Boolean, primary_key=True, server_default=sa.true())
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.false())
    allow_creation: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.true())
    max_topics: Mapped[int] = mapped_column(Integer, nullable=False, server_default="30")
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    last_result: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    activity_start_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    cycle_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.false())
    run_token: Mapped[uuid.UUID | None] = mapped_column(postgresql.UUID)
    run_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint("singleton", name="conversation_topic_settings_singleton_check"),
        CheckConstraint("(run_token IS NULL) = (run_expires_at IS NULL)", name="topic_run_lease_pair"),
        CheckConstraint("max_topics BETWEEN 1 AND 100", name="conversation_topic_settings_max_topics_check"),
    )


class ConversationTopic(Base):
    __tablename__ = "conversation_topics"
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.true())
    color: Mapped[str] = mapped_column(Text, nullable=False, server_default="#4285F4")
    source: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        CheckConstraint("color ~ '^#[0-9A-Fa-f]{6}$'", name="conversation_topic_color_check"),
        CheckConstraint("length(name) BETWEEN 1 AND 80", name="conversation_topics_name_check"),
        CheckConstraint("length(description) BETWEEN 1 AND 500", name="conversation_topics_description_check"),
        CheckConstraint("source IN ('system', 'admin', 'model')", name="conversation_topics_source_check"),
        CheckConstraint(
            "id <> 'other' OR (name = 'Other' AND active AND source = 'system')", name="conversation_topics_check"
        ),
    )


class ConversationTopicProgress(Base):
    __tablename__ = "conversation_topic_progress"
    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)
    claim_token: Mapped[uuid.UUID] = mapped_column(postgresql.UUID, nullable=False)
    failure_streak: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    retry_not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    source_digest: Mapped[str | None] = mapped_column(Text)
    source_ids: Mapped[Any | None] = mapped_column(JSONB)
    model: Mapped[str | None] = mapped_column(Text)
    catalog_revision: Mapped[int | None] = mapped_column(BigInteger)
    prompt_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    error: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (
        CheckConstraint(
            "status IN ('claimed','dispatching','succeeded','retry','failed','too_large')",
            name="conversation_topic_progress_status_check",
        ),
        CheckConstraint("failure_streak >= 0", name="conversation_topic_progress_failure_streak_check"),
        Index(
            "conversation_topic_retry_idx",
            "retry_not_before",
            "updated_at",
            postgresql_where=sa.text("status = 'retry'"),
        ),
    )


class ConversationTopicAssignment(Base):
    __tablename__ = "conversation_topic_assignments"
    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    topic_id: Mapped[str] = mapped_column(Text, ForeignKey("conversation_topics.id"), primary_key=True)


class CatalogOwnershipActivation(Base):
    """Durable per-tenant writer barrier; readers enforce ownership unconditionally."""

    __tablename__ = "catalog_ownership_activation"
    id: Mapped[int] = mapped_column(
        sa.SmallInteger,
        primary_key=True,
        server_default=sa.text("nextval('catalog_ownership_activation_id_seq'::regclass)"),
    )
    state: Mapped[str] = mapped_column(Text, nullable=False)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    receipt: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    receipt_sha256: Mapped[str | None] = mapped_column(Text, nullable=True)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_catalog_owner_activation_singleton"),
        CheckConstraint("state IN ('inactive', 'active')", name="ck_catalog_owner_activation_state"),
        CheckConstraint("revision >= 0", name="ck_catalog_owner_activation_revision"),
        CheckConstraint(
            "receipt_sha256 IS NULL OR receipt_sha256 ~ '^[0-9a-f]{64}$'", name="ck_catalog_owner_activation_hash"
        ),
        CheckConstraint(
            "(receipt IS NULL AND receipt_sha256 IS NULL AND activated_at IS NULL AND state = 'inactive') OR "
            "(receipt IS NOT NULL AND receipt_sha256 IS NOT NULL AND activated_at IS NOT NULL)",
            name="ck_catalog_owner_activation_receipt",
        ),
    )


class AgentMcpExposure(Base):
    """Per-agent MCP server exposure, served at ``/mcp/x/{public_id}``."""

    __tablename__ = "agent_mcp_exposures"

    agent_id: Mapped[str] = mapped_column(String(255), ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    public_id: Mapped[str] = mapped_column(String(32), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    enabled_tools: Mapped[Any] = mapped_column(JSONB, nullable=False)
    server_name: Mapped[str] = mapped_column(String(64), nullable=False)
    instructions: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    updated_by_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("public_id", name="uq_agent_mcp_exposures_public_id"),
        CheckConstraint(
            "public_id ~ '^agx_[A-Za-z0-9_-]{22}$'",
            name="check_agent_mcp_exposures_public_id",
        ),
        CheckConstraint(
            "jsonb_typeof(enabled_tools) = 'array'",
            name="check_agent_mcp_exposures_enabled_tools_array",
        ),
        CheckConstraint(
            'enabled_tools <@ \'["get_prompt", "list_skills", "get_skill", "list_knowledgebases", '
            '"search_knowledgebase", "read_knowledgebase_document", "ask_agent"]\'::jsonb',
            name="check_agent_mcp_exposures_enabled_tools_known",
        ),
        CheckConstraint(
            "server_name ~ '^[a-z0-9][a-z0-9_-]{0,63}$'",
            name="check_agent_mcp_exposures_server_name",
        ),
    )


class AgentMcpGrant(Base):
    """One user's OAuth grant for one MCP client on one agent exposure URL."""

    __tablename__ = "agent_mcp_grants"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    agent_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("agent_mcp_exposures.agent_id", ondelete="CASCADE"), nullable=False, index=True
    )
    public_id: Mapped[str] = mapped_column(String(32), nullable=False)
    user_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    user_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    user_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    user_permissions: Mapped[Any] = mapped_column(JSONB, nullable=False)
    client_id: Mapped[str] = mapped_column(Text, nullable=False)
    client_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    redirect_uri: Mapped[str] = mapped_column(Text, nullable=False)
    scope: Mapped[str] = mapped_column(String(255), nullable=False)
    code_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    code_challenge: Mapped[str | None] = mapped_column(String(128), nullable=True)
    code_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    refresh_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    previous_refresh_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    refresh_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    upstream_refresh_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("code_hash", name="uq_agent_mcp_grants_code_hash"),
        UniqueConstraint("refresh_token_hash", name="uq_agent_mcp_grants_refresh_token_hash"),
        CheckConstraint(
            "jsonb_typeof(user_permissions) = 'array'",
            name="check_agent_mcp_grants_user_permissions_array",
        ),
    )


class AgentMcpRun(Base):
    """One ask_agent turn; ``id`` doubles as the chat ``message_id`` so a retried call is the same turn."""

    __tablename__ = "agent_mcp_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    grant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_mcp_grants.id", ondelete="CASCADE"), nullable=False
    )
    request_key: Mapped[str] = mapped_column(String(64), nullable=False)
    conversation_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    result: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    lease_owner_id: Mapped[uuid.UUID | None] = mapped_column(postgresql.UUID(as_uuid=True), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=sa.text("(now() + '00:30:00'::interval)")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_agent_mcp_runs_grant_request_key", "grant_id", "request_key"),
        Index("ix_agent_mcp_runs_lease_expiry", "lease_expires_at", postgresql_where=sa.text("status = 'running'")),
        Index("ix_agent_mcp_runs_terminal_age", "updated_at", postgresql_where=sa.text("status <> 'running'")),
        CheckConstraint(
            "status <> 'running' OR lease_expires_at IS NOT NULL", name="check_agent_mcp_runs_running_lease"
        ),
        CheckConstraint("status IN ('running', 'completed', 'failed')", name="check_agent_mcp_runs_status"),
    )


class ConversationUntrustedContent(Base):
    """A tool that returned untrusted content into a conversation: one row per tool and content-trust label."""

    __tablename__ = "conversation_untrusted_content"

    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    tool_name: Mapped[str] = mapped_column(String(255), primary_key=True)
    content_trust: Mapped[str] = mapped_column(String(64), primary_key=True)
    first_call_id: Mapped[str] = mapped_column(String(255), nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "tool_name <> '' AND content_trust <> '' AND first_call_id <> ''",
            name="check_conversation_untrusted_content_text",
        ),
    )


class ConnectionModel(Base):
    """One connected provider account: a member's own (``owner_kind='user'``) or a shared workspace account."""

    __tablename__ = "connections"

    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    provider_id: Mapped[str] = mapped_column(String(128), nullable=False)
    auth_method: Mapped[str] = mapped_column(String(32), nullable=False)
    owner_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    external_account_id: Mapped[str] = mapped_column(String(255), nullable=False)
    label: Mapped[str] = mapped_column(String(255), nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False)
    granted_capabilities: Mapped[Any] = mapped_column(JSONB, nullable=False)
    granted_scopes: Mapped[Any] = mapped_column(JSONB, nullable=False)
    shared_with: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    credential_source: Mapped[str] = mapped_column(String(16), nullable=False, server_default=sa.text("'stored'"))
    secret_ciphertext: Mapped[str | None] = mapped_column(Text, nullable=True)
    key_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    secret_hints: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    secret_version: Mapped[int] = mapped_column(Integer, nullable=False)
    offline: Mapped[bool] = mapped_column(Boolean, nullable=False)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    issuer: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "auth_method IN ('oauth2_authorization_code', 'api_key', 'personal_access_token')",
            name="check_connections_auth_method",
        ),
        CheckConstraint(
            "(owner_kind = 'user' AND owner_user_id IS NOT NULL AND owner_user_id = btrim(owner_user_id) "
            "AND owner_user_id <> '' AND shared_with IS NULL) OR "
            "(owner_kind = 'workspace' AND owner_user_id IS NULL "
            "AND (shared_with IS NULL OR jsonb_typeof(shared_with) = 'array'))",
            name="check_connections_owner",
        ),
        CheckConstraint(
            "(credential_source = 'stored' AND secret_ciphertext IS NOT NULL AND key_id IS NOT NULL) OR "
            "(credential_source = 'platform' AND secret_ciphertext IS NULL AND key_id IS NULL "
            "AND auth_method = 'api_key' AND owner_kind = 'workspace')",
            name="check_connections_credential_source",
        ),
        CheckConstraint(
            "secret_hints IS NULL OR jsonb_typeof(secret_hints) = 'object'",
            name="check_connections_secret_hints",
        ),
        CheckConstraint(
            "status IN ('active', 'needs_reauth', 'revoked', 'disabled')",
            name="check_connections_status",
        ),
        CheckConstraint(
            "jsonb_typeof(granted_capabilities) = 'array' AND jsonb_typeof(granted_scopes) = 'array'",
            name="check_connections_grants_arrays",
        ),
        CheckConstraint("secret_version > 0", name="check_connections_secret_version"),
        CheckConstraint(
            "external_account_id <> '' AND label <> '' AND provider_id <> ''",
            name="check_connections_identity_text",
        ),
        Index(
            "uq_connections_user_account",
            "owner_user_id",
            "provider_id",
            "external_account_id",
            unique=True,
            postgresql_where=sa.text("owner_kind = 'user'"),
        ),
        Index(
            "uq_connections_workspace_account",
            "provider_id",
            "external_account_id",
            unique=True,
            postgresql_where=sa.text("owner_kind = 'workspace'"),
        ),
        Index(
            "uq_connections_user_default",
            "owner_user_id",
            "provider_id",
            unique=True,
            postgresql_where=sa.text("owner_kind = 'user' AND is_default"),
        ),
        Index(
            "uq_connections_workspace_default",
            "provider_id",
            unique=True,
            postgresql_where=sa.text("owner_kind = 'workspace' AND is_default"),
        ),
    )


class ConnectionOauthState(Base):
    """A pending, single-use OAuth authorization flow for a member connecting a provider account."""

    __tablename__ = "connection_oauth_states"

    state: Mapped[str] = mapped_column(String(255), primary_key=True)
    provider_id: Mapped[str] = mapped_column(String(128), nullable=False)
    user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    requested_capabilities: Mapped[Any] = mapped_column(JSONB, nullable=False)
    requested_scopes: Mapped[Any] = mapped_column(JSONB, nullable=False)
    redirect_uri: Mapped[str] = mapped_column(Text, nullable=False)
    completion_url: Mapped[str] = mapped_column(Text, nullable=False)
    verifier_ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    key_id: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint("user_id = btrim(user_id) AND user_id <> ''", name="check_connection_oauth_states_user"),
        CheckConstraint(
            "jsonb_typeof(requested_capabilities) = 'array' AND jsonb_typeof(requested_scopes) = 'array'",
            name="check_connection_oauth_states_arrays",
        ),
        Index("idx_connection_oauth_states_expires_at", "expires_at"),
    )


class ApprovalDispatchWait(Base):
    """A pre-execution approval intent owned by one durable background job."""

    __tablename__ = "approval_dispatch_waits"
    __table_args__ = (
        CheckConstraint("jsonb_typeof(request) = 'object'", name="approval_dispatch_wait_request_object"),
        CheckConstraint("protocol IN ('background_v1','foreground_v1')", name="approval_dispatch_wait_protocol"),
        Index(
            "approval_dispatch_waits_parked_idx",
            "parked_at",
            "job_id",
            postgresql_where=sa.text("parked_at IS NOT NULL"),
        ),
    )

    job_id: Mapped[str] = mapped_column(String, ForeignKey("batch_jobs.id", ondelete="CASCADE"), primary_key=True)
    approval_id: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    request: Mapped[dict] = mapped_column(JSONB, nullable=False)
    protocol: Mapped[str] = mapped_column(String(32), nullable=False, server_default="background_v1")
    parent_call_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    root_call_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    parked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ForegroundContinuation(Base):
    """One positively certified ordinary root join and its exact recovery job."""

    __tablename__ = "foreground_continuations"
    run_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversation_runs.id", ondelete="CASCADE"), primary_key=True
    )
    job_id: Mapped[str] = mapped_column(String, ForeignKey("batch_jobs.id", ondelete="CASCADE"), unique=True)
    checkpoint: Mapped[dict] = mapped_column(JSONB, nullable=False)
    issuer: Mapped[dict] = mapped_column(JSONB, nullable=False)
    phase: Mapped[str] = mapped_column(String(32), nullable=False)
    generations: Mapped[list] = mapped_column(JSONB, nullable=False)
    __table_args__ = (
        CheckConstraint("jsonb_typeof(checkpoint)='object'", name="foreground_continuation_checkpoint_object"),
        CheckConstraint("jsonb_typeof(issuer)='object'", name="foreground_continuation_issuer_object"),
        CheckConstraint("jsonb_typeof(generations)='array'", name="foreground_continuation_generations_array"),
        CheckConstraint("phase IN ('joined','model_dispatching')", name="foreground_continuation_phase"),
    )


class ForegroundApprovalCheckpoint(Base):
    """Exact root handoffs, linked to one predecessor without replacing prior wait evidence."""

    __tablename__ = "foreground_approval_checkpoints"
    __table_args__ = (
        UniqueConstraint("predecessor_job_id", name="uq_foreground_approval_successor"),
        CheckConstraint(
            "predecessor_job_id IS NULL OR predecessor_job_id <> job_id", name="foreground_approval_successor_not_self"
        ),
        Index(
            "uq_foreground_approval_initial_run",
            "run_id",
            unique=True,
            postgresql_where=sa.text("predecessor_job_id IS NULL"),
        ),
        Index("ix_foreground_approval_run", "run_id"),
        CheckConstraint("jsonb_typeof(checkpoint)='object'", name="foreground_approval_checkpoint_object"),
        CheckConstraint("jsonb_typeof(original_writer)='object'", name="foreground_approval_original_writer_object"),
        CheckConstraint(
            "step_recovery IS NULL OR jsonb_typeof(step_recovery)='object'", name="foreground_step_recovery_object"
        ),
    )
    job_id: Mapped[str] = mapped_column(
        String, ForeignKey("approval_dispatch_waits.job_id", ondelete="CASCADE"), primary_key=True
    )
    run_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversation_runs.id", ondelete="CASCADE"), nullable=False
    )
    predecessor_job_id: Mapped[str | None] = mapped_column(
        String,
        ForeignKey(
            "foreground_approval_checkpoints.job_id", ondelete="RESTRICT", name="fk_foreground_approval_predecessor"
        ),
        nullable=True,
    )
    checkpoint: Mapped[dict] = mapped_column(JSONB, nullable=False)
    original_writer: Mapped[dict] = mapped_column(JSONB, nullable=False)
    step_recovery: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    parked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ConversationWakeBudget(Base):
    """One durable fan-out allowance per conversation's active interim-message burst."""

    __tablename__ = "conversation_wake_budgets"

    conversation_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    chain_id: Mapped[str] = mapped_column(Text, primary_key=True, server_default=sa.text("''"))
    wake_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    __table_args__ = (
        CheckConstraint("wake_count>=1", name="check_conversation_wake_budget_positive"),
        Index("idx_conversation_wake_expiry", "expires_at"),
    )


class IconAsset(Base):
    """Small processed PNGs kept with their tenant's transactional configuration."""

    __tablename__ = "icon_assets"
    id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    png: Mapped[bytes] = mapped_column(sa.LargeBinary(), nullable=False)
    __table_args__ = (CheckConstraint("octet_length(png) BETWEEN 1 AND 262144", name="icon_asset_png_size"),)


class IconAssetReference(Base):
    """Database-maintained references, including icons nested in prompt-chip settings."""

    __tablename__ = "icon_asset_references"
    resource_type: Mapped[str] = mapped_column(String(32), primary_key=True)
    resource_id: Mapped[str] = mapped_column(Text, primary_key=True)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("icon_assets.id", name="fk_icon_asset_reference", ondelete="RESTRICT"),
        primary_key=True,
    )
    __table_args__ = (Index("ix_icon_asset_references_asset", "asset_id"),)


class CoreMemoryWithdrawal(Base):
    """Scoped withdrawal counters; immutable frozen prompt history remains retained."""

    __tablename__ = "core_memory_withdrawals"
    scope_key: Mapped[bytes] = mapped_column(sa.LargeBinary(), primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=sa.text("1"))
    __table_args__ = (
        CheckConstraint("octet_length(scope_key) = 32", name="core_memory_withdrawal_key"),
        CheckConstraint("revision > 0", name="core_memory_withdrawal_revision"),
    )
