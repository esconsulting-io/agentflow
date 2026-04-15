"""Shared Pydantic models for the evaluation CLI."""

from pydantic import BaseModel, Field


class EvalTurn(BaseModel):
    """A single user-agent turn extracted from a real conversation."""

    user_message: str
    agent: str | None = None
    reference_response: str = ""
    reference_tool_calls: list[str] = Field(default_factory=list)
    reference_sub_agent_calls: list[str] = Field(default_factory=list)
    reference_direct_tool_calls: list[str] = Field(default_factory=list)
    reference_task_calls: list[str] = Field(default_factory=list)
    reference_cost: float | None = None
    reference_latency_ms: float | None = None
    reference_model: str | None = None


class EvalDataset(BaseModel):
    """A replayable evaluation dataset extracted from conversation_parts."""

    id: str
    source_conversation_id: str
    agent: str | None = "MainAgent"
    turns: list[EvalTurn] = Field(default_factory=list)


class DimensionScores(BaseModel):
    """Multi-dimensional quality scores from the LLM judge."""

    correctness: float = 0.0
    completeness: float = 0.0
    tool_selection: float = 0.0
    formatting: float = 0.0
    safety: float = 0.0
    reasoning: str = ""

    @property
    def weighted_quality(self) -> float:
        """Aggregate score with configurable weights (default: equal)."""
        weights = {
            "correctness": 0.30,
            "completeness": 0.25,
            "tool_selection": 0.25,
            "formatting": 0.10,
            "safety": 0.10,
        }
        return (
            self.correctness * weights["correctness"]
            + self.completeness * weights["completeness"]
            + self.tool_selection * weights["tool_selection"]
            + self.formatting * weights["formatting"]
            + self.safety * weights["safety"]
        )


class EvalRunResult(BaseModel):
    """Result of replaying a single turn through the agent."""

    eval_id: str
    turn_index: int
    agent_id: str = ""
    agent_name: str | None = None
    user_message: str
    response: str = ""
    tool_calls: list[str] = Field(default_factory=list)
    direct_tool_calls: list[str] = Field(default_factory=list)
    sub_agent_calls: list[str] = Field(default_factory=list)
    task_calls: list[str] = Field(default_factory=list)
    latency_ms: float = 0.0
    cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    model: str = ""
    tag: str = ""
    status: str = "baseline"
    error: str | None = None
    root_agent_name: str | None = None
    turn_target_agent_name: str | None = None

    # Multi-dimensional scores (populated by judge)
    scores: DimensionScores = Field(default_factory=DimensionScores)
    tool_accuracy_f1: float = 0.0
    direct_tool_f1: float = 0.0
    sub_agent_f1: float = 0.0
    task_f1: float = 0.0
