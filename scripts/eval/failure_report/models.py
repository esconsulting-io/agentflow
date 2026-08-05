"""Data models for the eval failure report pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class TraceSummary:
    """Compact trace digest for LLM analysis (not the full trace)."""

    tools: list[str] = field(default_factory=list)
    sub_agents: list[str] = field(default_factory=list)
    final_response: str = ""
    step_count: int | None = None
    duration_ms: int | None = None
    errors: list[str] = field(default_factory=list)
    trace_available: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "tools": self.tools,
            "sub_agents": self.sub_agents,
            "final_response_preview": self.final_response[:800],
            "step_count": self.step_count,
            "duration_ms": self.duration_ms,
            "errors": self.errors,
            "trace_available": self.trace_available,
        }


@dataclass
class ModelResult:
    """One model's outcome for a scenario from its latest full run."""

    model: str
    run_id: str
    passed: bool
    primary_failure: str
    reasoning: str
    actual_tool_calls: list[str]
    actual_response: str
    trace: TraceSummary

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "run_id": self.run_id,
            "passed": self.passed,
            "primary_failure": self.primary_failure,
            "reasoning": self.reasoning[:1200],
            "actual_tool_calls": self.actual_tool_calls,
            "actual_response_preview": self.actual_response[:600],
            "trace": self.trace.to_dict(),
        }


@dataclass
class ScenarioReport:
    """Aggregated data for one scenario with <100% pass rate."""

    scenario_id: str
    user_message: str
    reference_response: str
    reference_tool_calls: list[str]
    tags: list[str]
    pass_count: int
    total_models: int
    passing_models: list[str]
    failing_models: list[str]
    model_results: list[ModelResult]
    issue_summary: str = ""
    llm_analysis: dict[str, Any] = field(default_factory=dict)

    @property
    def pass_rate(self) -> float:
        if not self.total_models:
            return 0.0
        return self.pass_count / self.total_models

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "user_message": self.user_message,
            "reference_response": self.reference_response,
            "reference_tool_calls": self.reference_tool_calls,
            "tags": self.tags,
            "pass_count": self.pass_count,
            "total_models": self.total_models,
            "pass_rate": self.pass_rate,
            "passing_models": self.passing_models,
            "failing_models": self.failing_models,
            "model_results": [result.to_dict() for result in self.model_results],
            "issue_summary": self.issue_summary,
            "llm_analysis": self.llm_analysis,
        }


@dataclass
class ExecutiveSummary:
    """LLM-generated report introduction."""

    paragraphs: list[str]
    representative_links: list[dict[str, str]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "paragraphs": self.paragraphs,
            "representative_links": self.representative_links,
        }
