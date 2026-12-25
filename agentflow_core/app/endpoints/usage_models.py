"""Responses and query models for usage reporting."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PositiveInt, field_validator

from agentflow_core.app.endpoints.budget import BudgetSubjectResponse
from agentflow_core.app.endpoints.decimal_response import DecimalCompatibilityResponse, ExactDecimal, LegacyDecimal
from agentflow_core.billing.usage_cache_metrics import UsageRange as RangeLiteral
from agentflow_core.budget.diagnostics import diagnostic_user_kind
from agentflow_core.identity.display import PrincipalDisplay
from agentflow_core.plugins.budget_principals import has_individual_budget


class UsageTotals(DecimalCompatibilityResponse):
    cost_usd: LegacyDecimal = Decimal(0)
    cost_usd_exact: ExactDecimal = Decimal(0)
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    uncached_input_tokens: int = 0
    cache_hit_rate: float | None = None
    reasoning_tokens: int = 0
    total_tokens: int = 0
    requests: int = 0
    failed_requests: int = 0
    embedding_requests: int = 0
    embedding_cost_usd: LegacyDecimal = Decimal(0)
    embedding_cost_usd_exact: ExactDecimal = Decimal(0)


class UsageBudget(DecimalCompatibilityResponse):
    tenant_cap_usd: LegacyDecimal
    tenant_cap_usd_exact: ExactDecimal
    recorded_monthly_cost_usd: LegacyDecimal = Decimal(0)
    recorded_monthly_cost_usd_exact: ExactDecimal = Decimal(0)
    remaining_usd: LegacyDecimal
    remaining_usd_exact: ExactDecimal
    percent_used: float


class UsageByDay(DecimalCompatibilityResponse):
    date: str = Field(..., description="YYYY-MM-DD in UTC")
    cost_usd: LegacyDecimal = Decimal(0)
    cost_usd_exact: ExactDecimal = Decimal(0)
    input_tokens: int = 0
    output_tokens: int = 0
    requests: int = 0


class UsageByModel(DecimalCompatibilityResponse):
    provider: str
    model: str
    is_embedding: bool = False
    cost_usd: LegacyDecimal = Decimal(0)
    cost_usd_exact: ExactDecimal = Decimal(0)
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    uncached_input_tokens: int = 0
    cache_hit_rate: float | None = None
    requests: int = 0


class UsageByDayModel(UsageByModel):
    date: str = Field(..., description="YYYY-MM-DD in UTC")


class UsageByUser(DecimalCompatibilityResponse):
    user_id: str | None
    principal_type: str
    principal: PrincipalDisplay | None = None
    cost_usd: LegacyDecimal = Decimal(0)
    cost_usd_exact: ExactDecimal = Decimal(0)
    requests: int = 0
    budget_editable: bool = False
    user_cap_usd: LegacyDecimal | None = None
    user_cap_usd_exact: ExactDecimal | None = None
    tenant_cap_usd: LegacyDecimal | None = None
    tenant_cap_usd_exact: ExactDecimal | None = None
    recorded_monthly_cost_usd: LegacyDecimal = Decimal(0)
    recorded_monthly_cost_usd_exact: ExactDecimal = Decimal(0)
    user_cap_remaining_usd: LegacyDecimal | None = None
    user_cap_remaining_usd_exact: ExactDecimal | None = None
    user_cap_percent_used: float | None = None


class UsageByAgent(DecimalCompatibilityResponse):
    agent_id: str | None
    agent_name: str | None
    cost_usd: LegacyDecimal = Decimal(0)
    cost_usd_exact: ExactDecimal = Decimal(0)
    requests: int = 0


class UsageComparison(BaseModel):
    """Changes versus preceding UTC calendar windows. Current day is in progress.

    Percent changes are in percent units; cache rate changes are percentage
    points. A zero baseline with nonzero current usage has no finite change.
    The month comparison uses the same day count, capped at the prior month's end.
    Recorded history has no preceding range, so its range changes are null.
    """

    previous_since: str | None
    previous_until: str | None
    previous_month_since: str
    previous_month_until: str
    cost_percent_change: float | None
    requests_percent_change: float | None
    input_tokens_percent_change: float | None
    output_tokens_percent_change: float | None
    cache_hit_rate_change_pp: float | None
    monthly_cost_percent_change: float | None


class UsageSummaryResponse(BaseModel):
    range: RangeLiteral
    since: str = Field(..., description="ISO-8601 UTC start of the window, or epoch for 'all'")
    totals: UsageTotals
    budget: UsageBudget
    comparison: UsageComparison | None = None
    by_day: list[UsageByDay]
    by_day_model: list[UsageByDayModel]
    by_model: list[UsageByModel]
    by_user: list[UsageByUser]
    by_agent: list[UsageByAgent]


class UsageAdmissionBalance(DecimalCompatibilityResponse):
    settled_usd: LegacyDecimal
    settled_usd_exact: ExactDecimal
    reserved_usd: LegacyDecimal
    reserved_usd_exact: ExactDecimal
    authorized_usd: LegacyDecimal
    authorized_usd_exact: ExactDecimal
    cap_usd: LegacyDecimal | None
    cap_usd_exact: ExactDecimal | None
    remaining_usd: LegacyDecimal | None
    remaining_usd_exact: ExactDecimal | None


class UsageFunderDiagnostic(UsageAdmissionBalance):
    subject: BudgetSubjectResponse
    generation: str
    policy_digest: str
    active_attempts: int


class UsageIndividualDiagnostic(UsageAdmissionBalance):
    principal_id: str
    principal_kind: Literal["human", "service"]
    principal: PrincipalDisplay | None = None
    limit_enabled: bool
    can_update: bool


class UsageEnforcementDiagnosticsResponse(BaseModel):
    scope_key: str
    tenant_name: str
    period_start: str
    observed_at: str
    # Budgets are always enforced; the field remains part of the diagnostics wire contract.
    chat_enforcement_enabled: Literal[True]
    policy_id: str
    policy_version: int
    primary_budget: UsageFunderDiagnostic
    user_scope: Literal["tenant_month"] = "tenant_month"
    user_budget_enabled: bool
    projection_revision: str
    principals: list[UsageIndividualDiagnostic]
    next_cursor: str | None


class UsageEnforcementQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_ids: list[str] = Field(max_length=500)

    @field_validator("user_ids")
    @classmethod
    def exact_user_ids(cls, values: list[str]) -> list[str]:
        if any(not has_individual_budget(diagnostic_user_kind(value), value) for value in values):
            raise ValueError("Admission diagnostics require human or chat bot identities")
        return values


class UsageUserBreakdownResponse(BaseModel):
    range: RangeLiteral
    since: str = Field(..., description="ISO-8601 UTC start of the window, or epoch for 'all'")
    user_id: str
    totals: UsageTotals
    by_model: list[UsageByModel]


class UsageMetricsTotals(DecimalCompatibilityResponse):
    requests: int = 0
    failed_requests: int = 0
    success_rate: float | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    uncached_input_tokens: int = 0
    cache_hit_rate: float | None = None
    total_tokens: int = 0
    embedding_requests: int = 0
    embedding_cost_usd: LegacyDecimal = Decimal(0)
    embedding_cost_usd_exact: ExactDecimal = Decimal(0)
    active_users: int = 0
    conversations: int = 0
    tool_calls: int = 0
    failed_tool_calls: int = 0
    tool_success_rate: float | None = None
    sub_agent_calls: int = 0
    failed_sub_agent_calls: int = 0
    sub_agent_success_rate: float | None = None
    feedback_total: int = 0
    feedback_thumbs_up: int = 0
    feedback_thumbs_down: int = 0
    feedback_positive_rate: float | None = None
    feedback_coverage: float | None = None
    assistant_messages: int = 0
    avg_request_duration_ms: float | None = None
    p50_request_duration_ms: float | None = None
    p95_request_duration_ms: float | None = None
    avg_tool_duration_ms: float | None = None
    p50_tool_duration_ms: float | None = None
    p95_tool_duration_ms: float | None = None
    avg_main_agent_run_duration_ms: float | None = None
    p95_main_agent_run_duration_ms: float | None = None
    avg_main_agent_reasoning_duration_ms: float | None = None
    p95_main_agent_reasoning_duration_ms: float | None = None
    avg_main_agent_response_duration_ms: float | None = None
    p95_main_agent_response_duration_ms: float | None = None
    avg_main_agent_direct_tool_duration_ms: float | None = None
    p95_main_agent_direct_tool_duration_ms: float | None = None
    avg_main_agent_sub_agent_duration_ms: float | None = None
    p95_main_agent_sub_agent_duration_ms: float | None = None
    avg_sub_agent_duration_ms: float | None = None
    p50_sub_agent_duration_ms: float | None = None
    p95_sub_agent_duration_ms: float | None = None
    avg_sub_agent_reasoning_duration_ms: float | None = None
    p95_sub_agent_reasoning_duration_ms: float | None = None
    avg_sub_agent_response_duration_ms: float | None = None
    p95_sub_agent_response_duration_ms: float | None = None
    avg_sub_agent_nested_tool_duration_ms: float | None = None
    p95_sub_agent_nested_tool_duration_ms: float | None = None
    avg_tool_calls_per_sub_agent_call: float | None = None
    avg_tokens_per_request: float | None = None
    requests_per_active_user: float | None = None


class UsageMetricsByDay(BaseModel):
    date: str = Field(..., description="YYYY-MM-DD in UTC")
    requests: int = 0
    failed_requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    active_users: int = 0
    conversations: int = 0
    tool_calls: int = 0
    failed_tool_calls: int = 0
    sub_agent_calls: int = 0
    failed_sub_agent_calls: int = 0
    feedback_thumbs_up: int = 0
    feedback_thumbs_down: int = 0
    avg_request_duration_ms: float | None = None
    avg_sub_agent_duration_ms: float | None = None
    avg_tool_calls_per_sub_agent_call: float | None = None


class UsageMetricsEntity(BaseModel):
    daily_counts: dict[date, PositiveInt] | None = Field(
        default=None,
        description=(
            "Counts by UTC calendar day for the five highest-volume entities in this breakdown. "
            "Omitted days in a supplied map have zero activity. A null map means the entity has no chart series."
        ),
    )


class UsageMetricsByModel(UsageMetricsEntity):
    provider: str
    model: str
    requests: int = 0
    failed_requests: int = 0
    success_rate: float | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    uncached_input_tokens: int = 0
    cache_hit_rate: float | None = None
    total_tokens: int = 0
    avg_duration_ms: float | None = None
    p5_duration_ms: float | None = None
    p50_duration_ms: float | None = None
    p95_duration_ms: float | None = None


class UsageMetricsByTool(UsageMetricsEntity):
    tool_name: str
    calls: int = 0
    failed_calls: int = 0
    success_rate: float | None = None
    avg_duration_ms: float | None = None
    p95_duration_ms: float | None = None
    last_called_at: str | None = None


class UsageMetricsBySubAgent(UsageMetricsEntity):
    sub_agent_name: str
    calls: int = 0
    failed_calls: int = 0
    success_rate: float | None = None
    avg_duration_ms: float | None = None
    p95_duration_ms: float | None = None
    avg_reasoning_duration_ms: float | None = None
    p95_reasoning_duration_ms: float | None = None
    avg_response_duration_ms: float | None = None
    p95_response_duration_ms: float | None = None
    avg_nested_tool_duration_ms: float | None = None
    p95_nested_tool_duration_ms: float | None = None
    avg_tool_calls_per_call: float | None = None
    last_called_at: str | None = None


class UsageMetricsByUser(BaseModel):
    user_id: str | None
    principal_type: str
    principal: PrincipalDisplay | None = None
    requests: int = 0
    failed_requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    conversations: int = 0
    tool_calls: int = 0
    failed_tool_calls: int = 0
    sub_agent_calls: int = 0
    failed_sub_agent_calls: int = 0
    feedback_thumbs_up: int = 0
    feedback_thumbs_down: int = 0
    avg_request_duration_ms: float | None = None


class UsageMetricsByAgent(BaseModel):
    agent_id: str | None
    agent_name: str | None
    requests: int = 0
    failed_requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    conversations: int = 0
    tool_calls: int = 0
    failed_tool_calls: int = 0
    sub_agent_calls: int = 0
    failed_sub_agent_calls: int = 0
    feedback_thumbs_up: int = 0
    feedback_thumbs_down: int = 0
    avg_request_duration_ms: float | None = None


class UsageHeatmapBucket(BaseModel):
    day_of_week: int = Field(..., ge=0, le=6, description="0=Sunday, 6=Saturday")
    day_label: str
    hour_utc: int = Field(..., ge=0, le=23)
    requests: int = 0
    active_users: int = 0
    tool_calls: int = 0
    sub_agent_calls: int = 0


class UsageMetricsComparison(BaseModel):
    """Changes against the preceding equally sized UTC calendar window.

    Today is still in progress. A zero baseline with nonzero current usage,
    or a period without measured latency, has no defined percentage change.
    """

    previous_since: str
    previous_until: str
    requests_percent_change: float | None
    active_users_percent_change: float | None
    conversations_percent_change: float | None
    p95_request_duration_ms_percent_change: float | None


class UsageMetricDeltas(UsageMetricsComparison):
    """Sub-agent deltas compare complete invocations grouped by their request start, including all child activity."""

    avg_request_duration_ms_percent_change: float | None
    p50_request_duration_ms_percent_change: float | None
    p95_tool_duration_ms_percent_change: float | None
    avg_sub_agent_duration_ms_percent_change: float | None
    avg_sub_agent_reasoning_duration_ms_percent_change: float | None
    avg_sub_agent_response_duration_ms_percent_change: float | None
    avg_sub_agent_nested_tool_duration_ms_percent_change: float | None
    avg_tool_calls_per_sub_agent_call_percent_change: float | None
    tool_calls_percent_change: float | None
    sub_agent_calls_percent_change: float | None
    requests_per_active_user_percent_change: float | None
    input_tokens_percent_change: float | None
    output_tokens_percent_change: float | None
    total_tokens_percent_change: float | None
    success_rate_percentage_point_change: float | None


class UsageMetricsComparisonResponse(BaseModel):
    range: RangeLiteral
    since: AwareDatetime
    comparison: UsageMetricDeltas | None


class UsageMetricsResponse(BaseModel):
    range: RangeLiteral
    since: str = Field(..., description="ISO-8601 UTC start of the window, or epoch for 'all'")
    totals: UsageMetricsTotals
    comparison: UsageMetricsComparison | None = None
    by_day: list[UsageMetricsByDay]
    by_model: list[UsageMetricsByModel]
    by_tool: list[UsageMetricsByTool]
    by_sub_agent: list[UsageMetricsBySubAgent]
    by_user: list[UsageMetricsByUser]
    by_agent: list[UsageMetricsByAgent]
    heatmap: list[UsageHeatmapBucket]


class UsageLatencyStageMetric(BaseModel):
    stage: str
    samples: int = 0
    avg_duration_ms: float | None = None
    p50_duration_ms: float | None = None
    p95_duration_ms: float | None = None


class UsageLatencyStagesResponse(BaseModel):
    range: RangeLiteral
    since: str = Field(..., description="ISO-8601 UTC start of the window, or epoch for 'all'")
    stages: list[UsageLatencyStageMetric]


class UsageEvent(DecimalCompatibilityResponse):
    id: str
    created_at: str
    usage_event_key: str | None = None
    tenant_name: str
    user_id: str | None = None
    principal_type: str
    agent_id: str | None = None
    agent_name: str | None = None
    conversation_id: str | None = None
    call_id: str | None = None
    provider: str
    model_name: str
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    input_cost_usd: LegacyDecimal | None = None
    input_cost_usd_exact: ExactDecimal | None = None
    output_cost_usd: LegacyDecimal | None = None
    output_cost_usd_exact: ExactDecimal | None = None
    cached_cost_usd: LegacyDecimal | None = None
    cached_cost_usd_exact: ExactDecimal | None = None
    cache_write_cost_usd: LegacyDecimal | None = None
    cache_write_cost_usd_exact: ExactDecimal | None = None
    total_cost_usd: LegacyDecimal | None = Field(
        default=None,
        description="Immutable event cost before append-only adjustments.",
    )
    total_cost_usd_exact: ExactDecimal | None = None
    adjustments_usd: LegacyDecimal | None = Field(
        default=None,
        description="Sum of adjustments applied to the immutable component costs.",
    )
    adjustments_usd_exact: ExactDecimal | None = None
    pricing_version: str | None = None
    pricing_basis: dict[str, object] = Field(default_factory=dict)
    duration_ms: int | None = None
    success: bool
    error_type: str | None = None
    metadata: dict[str, object] = Field(default_factory=dict)


class UsageEventsResponse(BaseModel):
    range: RangeLiteral
    since: str
    limit: int
    offset: Literal[0] = 0
    total: None = None
    has_more: bool
    next_cursor: str | None = None
    events: list[UsageEvent]


class PromptCompositionDay(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    date: str
    requests: int = Field(ge=0)
    captured_requests: int = Field(ge=0)
    estimated_requests: int = Field(ge=0)
    pending_requests: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    covered_input_tokens: int = Field(ge=0)
    system_tokens: int = Field(ge=0)
    tool_tokens: int = Field(ge=0)
    conversation_tokens: int = Field(ge=0)


class PromptCompositionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    range: RangeLiteral
    by_day: list[PromptCompositionDay]
