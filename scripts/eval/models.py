"""Shared Pydantic models for the evaluation CLI."""

from pydantic import BaseModel, Field


class EvalTurn(BaseModel):
    """A single user-agent turn extracted from a real conversation."""

    user_message: str
    reference_response: str = ""
    reference_tool_calls: list[str] = Field(default_factory=list)
    reference_cost: float | None = None
    reference_latency_ms: float | None = None
    reference_model: str | None = None


class EvalDataset(BaseModel):
    """A replayable evaluation dataset extracted from conversation_parts."""

    id: str
    source_conversation_id: str
    agent: str = "MainAgent"
    turns: list[EvalTurn] = Field(default_factory=list)


class EvalRunResult(BaseModel):
    """Result of replaying a single turn through the agent."""

    eval_id: str
    turn_index: int
    user_message: str
    response: str = ""
    tool_calls: list[str] = Field(default_factory=list)
    latency_ms: float = 0.0
    cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    model: str = ""
    tag: str = ""
    status: str = "baseline"
    error: str | None = None
