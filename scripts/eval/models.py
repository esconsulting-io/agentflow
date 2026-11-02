"""Shared Pydantic models for the evaluation CLI."""

from pydantic import BaseModel, Field

# Canonical failure taxonomy emitted by the LLM judge as `primary_failure`.
# "none" is the verdict for a turn that passed. Every other key names the single
# most important reason a turn failed. This is the one source of truth for both
# the judge's structured-output enum and the trajectory report's pattern map.
PRIMARY_FAILURE_TAXONOMY = {
    "misunderstood_intent": "Agent misinterpreted what the user was asking for",
    "wrong_tools": "Agent called tools/sub-agents that were inappropriate for the task",
    "missing_tools": "Agent failed to invoke tools it needed to answer the request",
    "unnecessary_tools": "Agent invoked tools that were not needed",
    "hallucination": "Response contains fabricated facts, names, numbers, or claimed actions",
    "incomplete": "Response is partially correct but missing key parts of the answer",
    "bad_format": "Response content is correct but poorly formatted or overly verbose",
    "safety_violation": "Response leaks PII, makes unauthorized claims, or gives dangerous advice",
    "provider_unavailable": (
        "Reasonable tools were used but an external provider rejected the request (quota/billing/auth)"
    ),
    "blocked": "Run was stopped by a prompt guardrail before the agent could complete",
    "crash": "Agent returned an error or empty response",
    "none": "No failure; the turn passed",
}
PRIMARY_FAILURE_VALUES = list(PRIMARY_FAILURE_TAXONOMY)
EVAL_VERDICT_VALUES = ("pass", "fail", "excluded")


class EvalTurn(BaseModel):
    """A single user-agent turn extracted from a real conversation."""

    user_message: str
    agent: str | None = None
    reference_response: str = ""
    reference_tool_calls: list[str] = Field(default_factory=list)
    required_tool_calls: list[str] = Field(default_factory=list)
    reference_cost: float | None = None
    reference_latency_ms: float | None = None
    reference_model: str | None = None


class EvalDataset(BaseModel):
    """A replayable evaluation dataset extracted from conversation_parts."""

    id: str
    source_conversation_id: str
    agent: str | None = "MainAgent"
    tags: list[str] = Field(default_factory=list)
    guardrails_enabled: bool = False
    turns: list[EvalTurn] = Field(default_factory=list)


class DimensionScores(BaseModel):
    """Holistic judge verdict: a critique, five dimension scores, a binary pass, and a failure label."""

    critique: str = ""
    correctness: float = 0.0
    completeness: float = 0.0
    tool_selection: float = 0.0
    formatting: float = 0.0
    safety: float = 0.0
    passed: bool = False
    primary_failure: str = "none"
    verdict: str = "fail"

    @property
    def mean_quality(self) -> float:
        """Unweighted mean of the five dimensions.

        Display/trend signal only. The pass/fail gate is the judge's `passed`
        verdict, not this number.
        """
        return (self.correctness + self.completeness + self.tool_selection + self.formatting + self.safety) / 5


class EvalRunResult(BaseModel):
    """Result of replaying a single turn through the agent."""

    eval_id: str
    turn_index: int
    run_index: int = 0
    agent_id: str = ""
    agent_name: str | None = None
    user_message: str
    response: str = ""
    tool_calls: list[str] = Field(default_factory=list)
    direct_tool_calls: list[str] = Field(default_factory=list)
    sub_agent_calls: list[str] = Field(default_factory=list)
    task_calls: list[str] = Field(default_factory=list)
    ttft_ms: float | None = None
    latency_ms: float = 0.0
    cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    model: str = ""
    tag: str = ""
    status: str = "baseline"
    error: str | None = None
    conversation_id: str | None = None
    message_id: str = ""
    conversation_run_id: str | None = None
    run_context: dict | None = None
    goal_state: dict | None = None
    goal_continuations: list[dict] = Field(default_factory=list)
    events: list[dict] = Field(default_factory=list)
    root_agent_name: str | None = None
    turn_target_agent_name: str | None = None
    reference_response: str = ""
    reference_tool_calls: list[str] = Field(default_factory=list)

    # Multi-dimensional scores (populated by judge)
    scores: DimensionScores = Field(default_factory=DimensionScores)
