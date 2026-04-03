"""
ATIF (Agent Trajectory Interchange Format) trajectory serializer.

Captures full agent execution traces in the ATIF v1.6 standardized format
for post-hoc trajectory analysis. Each trajectory records every step of agent
execution including tool calls, observations, reasoning, and metrics.

Usage:
    collector = TrajectoryCollector(agent_name="MainAgent", model="openai/gpt-4o")
    collector.add_user_message("What meetings do I have?")
    collector.add_tool_call("get_meetings", {"date": "today"}, result="...", duration_ms=450)
    collector.add_agent_response("You have 3 meetings today.")
    trajectory = collector.finalize(tokens_in=2500, tokens_out=800, cost=0.0245)
    trajectory.to_json()
    trajectory.to_file("trajectories/session_abc.json")
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from framework.logging.enhanced_logger import get_logger
from framework.models.enums import ExecutionType
from framework.models.executable import Event, EventType

logger = get_logger()

__all__ = [
    "AgentInfo",
    "AgentTrajectory",
    "ToolCallRecord",
    "TrajectoryCollector",
    "TrajectoryMetrics",
    "TrajectoryMetricsExtra",
    "TrajectoryStep",
]

SCHEMA_VERSION = "ATIF-v1.6"

StepSource = Literal["user", "agent", "tool", "sub_agent", "system"]
ToolCallStatus = Literal["success", "error", "timeout", "cancelled"]


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class ToolCallRecord(BaseModel):
    """Record of a single tool invocation."""

    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    result: str = ""
    duration_ms: float = 0.0
    status: ToolCallStatus = "success"


class TrajectoryStep(BaseModel):
    """A single step in an agent execution trajectory."""

    step_id: int
    timestamp: str = Field(description="ISO 8601 timestamp")
    source: StepSource
    message: str | None = None
    tool_calls: list[ToolCallRecord] | None = None
    observation: dict[str, Any] | None = None
    reasoning_content: str | None = None
    model_name: str | None = None


class AgentInfo(BaseModel):
    """Identifying information for the agent that produced the trajectory."""

    name: str
    version: str = "1.0.0"
    model_name: str | None = None


class TrajectoryMetricsExtra(BaseModel):
    """Extended metrics beyond raw token counts."""

    duration_ms: float = 0.0
    num_turns: int = 0
    agent_name: str = ""
    tools_used: list[str] = Field(default_factory=list)
    sub_agents_invoked: list[str] = Field(default_factory=list)


class TrajectoryMetrics(BaseModel):
    """Aggregated metrics for the entire trajectory."""

    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_cached_tokens: int = 0
    total_cost_usd: float = 0.0
    total_steps: int = 0
    extra: TrajectoryMetricsExtra = Field(default_factory=TrajectoryMetricsExtra)


class AgentTrajectory(BaseModel):
    """Full execution trajectory for an agent run (ATIF v1.6)."""

    schema_version: str = SCHEMA_VERSION
    session_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    agent: AgentInfo
    steps: list[TrajectoryStep] = Field(default_factory=list)
    final_metrics: TrajectoryMetrics = Field(default_factory=TrajectoryMetrics)

    # ------------------------------------------------------------------
    # Serialization helpers
    # ------------------------------------------------------------------

    def to_json(self, *, indent: int = 2) -> str:
        """Serialize the trajectory to a JSON string."""
        return self.model_dump_json(indent=indent)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the trajectory to a plain dictionary."""
        return self.model_dump()

    def to_file(self, path: str | Path) -> Path:
        """Write the trajectory JSON to a file, creating parent directories as needed.

        Returns the resolved path that was written.
        """
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(self.to_json(), encoding="utf-8")
        logger.info(f"Trajectory written to {dest}")
        return dest

    # ------------------------------------------------------------------
    # Deserialization
    # ------------------------------------------------------------------

    @classmethod
    def from_file(cls, path: str | Path) -> AgentTrajectory:
        """Load a trajectory from a JSON file."""
        raw = Path(path).read_text(encoding="utf-8")
        return cls.model_validate_json(raw)

    # ------------------------------------------------------------------
    # Event-stream reconstruction
    # ------------------------------------------------------------------

    @classmethod
    def from_events(
        cls,
        events: list[Event],
        *,
        agent_name: str = "UnknownAgent",
        agent_version: str = "1.0.0",
        model_name: str | None = None,
        session_id: str | None = None,
    ) -> AgentTrajectory:
        """Reconstruct a trajectory from AgentFlow's Event stream.

        This walks the list of ``Event`` objects emitted during execution
        and translates them into ATIF ``TrajectoryStep`` entries.  The
        mapping is best-effort: START events with an ``agent`` role become
        user or agent steps, DELTA events accumulate text, and END events
        close out tool / agent spans with metrics.

        Args:
            events: Ordered list of ``Event`` objects from an execution run.
            agent_name: Fallback name when the event metadata does not carry one.
            agent_version: Semantic version of the agent.
            model_name: Default model name to attach to agent steps.
            session_id: Optional override; a UUID is generated when omitted.
        """
        steps: list[TrajectoryStep] = []
        step_counter = 0
        tools_used: list[str] = []
        sub_agents_invoked: list[str] = []

        # Track open tool spans so we can attach duration and result on END.
        open_tool_spans: dict[str, _ToolSpanState] = {}
        # Track accumulated deltas per call_id.
        delta_buffers: dict[str, list[str]] = {}

        total_input_tokens = 0
        total_output_tokens = 0
        total_cost = 0.0
        start_ts: float | None = None
        end_ts: float | None = None

        for event in events:
            ts = _event_iso_ts(event)

            if start_ts is None and event.timestamp:
                start_ts = event.timestamp.timestamp()
            if event.timestamp:
                end_ts = event.timestamp.timestamp()

            # ----- START events -----
            if event.type == EventType.START:
                content = event.content if isinstance(event.content, dict) else {}
                role = content.get("role", "")
                name = content.get("name", "")
                user_input = content.get("input", "")

                if role in (ExecutionType.TOOL.value, ExecutionType.SUB_TOOL.value):
                    # Begin tracking a tool span; we emit the step on END.
                    open_tool_spans[event.call_id] = _ToolSpanState(
                        name=name,
                        arguments=user_input if isinstance(user_input, dict) else {"input": user_input},
                        start_time=event.timestamp.timestamp() if event.timestamp else time.time(),
                    )
                elif role == ExecutionType.SUB_AGENT.value:
                    sub_agents_invoked.append(name)
                    step_counter += 1
                    steps.append(
                        TrajectoryStep(
                            step_id=step_counter,
                            timestamp=ts,
                            source="sub_agent",
                            message=f"Invoking sub-agent: {name}",
                            model_name=model_name,
                        )
                    )
                elif role == ExecutionType.AGENT.value and user_input:
                    # Root agent start => treat input as a user message.
                    step_counter += 1
                    steps.append(
                        TrajectoryStep(
                            step_id=step_counter,
                            timestamp=ts,
                            source="user",
                            message=str(user_input),
                        )
                    )

            # ----- DELTA events -----
            elif event.type == EventType.DELTA:
                cid = event.call_id
                text = str(event.content) if event.content is not None else ""
                delta_buffers.setdefault(cid, []).append(text)

            # ----- END events -----
            elif event.type == EventType.END:
                content = event.content if isinstance(event.content, dict) else {}

                # Collect metrics from END payload.
                total_input_tokens += int(content.get("input_tokens", 0))
                total_output_tokens += int(content.get("output_tokens", 0))
                total_cost += float(content.get("total_cost", 0.0))

                if event.call_id in open_tool_spans:
                    # Close a tool span.
                    span = open_tool_spans.pop(event.call_id)
                    end_time = event.timestamp.timestamp() if event.timestamp else time.time()
                    duration_ms = (end_time - span.start_time) * 1000

                    result_text = ""
                    if "result" in content:
                        raw = content["result"]
                        result_text = raw if isinstance(raw, str) else json.dumps(raw)
                    elif event.call_id in delta_buffers:
                        result_text = "".join(delta_buffers.pop(event.call_id))

                    success = content.get("success", True)
                    status: ToolCallStatus = "success" if success else "error"

                    tool_record = ToolCallRecord(
                        name=span.name,
                        arguments=span.arguments,
                        result=result_text,
                        duration_ms=round(duration_ms, 2),
                        status=status,
                    )
                    if span.name not in tools_used:
                        tools_used.append(span.name)

                    step_counter += 1
                    steps.append(
                        TrajectoryStep(
                            step_id=step_counter,
                            timestamp=ts,
                            source="tool",
                            message=None,
                            tool_calls=[tool_record],
                            observation={"text": result_text[:500]} if result_text else None,
                            model_name=model_name,
                        )
                    )
                else:
                    # Agent or sub-agent END: flush accumulated deltas as agent response.
                    accumulated = ""
                    if event.call_id in delta_buffers:
                        accumulated = "".join(delta_buffers.pop(event.call_id))

                    result_text = ""
                    if "result" in content:
                        raw = content["result"]
                        result_text = raw if isinstance(raw, str) else json.dumps(raw)

                    message = accumulated or result_text
                    if message:
                        step_counter += 1
                        steps.append(
                            TrajectoryStep(
                                step_id=step_counter,
                                timestamp=ts,
                                source="agent",
                                message=message,
                                model_name=model_name,
                            )
                        )

            # ----- ERROR events -----
            elif event.type == EventType.ERROR:
                content = event.content if isinstance(event.content, dict) else {}
                error_msg = content.get("error_message", str(event.content))
                error_type = content.get("error_type", "ExecutionError")

                # Close tool span if this error belongs to one.
                if event.call_id in open_tool_spans:
                    span = open_tool_spans.pop(event.call_id)
                    end_time = event.timestamp.timestamp() if event.timestamp else time.time()
                    duration_ms = (end_time - span.start_time) * 1000
                    tool_record = ToolCallRecord(
                        name=span.name,
                        arguments=span.arguments,
                        result=error_msg,
                        duration_ms=round(duration_ms, 2),
                        status="error",
                    )
                    if span.name not in tools_used:
                        tools_used.append(span.name)
                    step_counter += 1
                    steps.append(
                        TrajectoryStep(
                            step_id=step_counter,
                            timestamp=ts,
                            source="tool",
                            tool_calls=[tool_record],
                            observation={"text": error_msg, "error_type": error_type},
                            model_name=model_name,
                        )
                    )
                else:
                    step_counter += 1
                    steps.append(
                        TrajectoryStep(
                            step_id=step_counter,
                            timestamp=ts,
                            source="system",
                            message=error_msg,
                            observation={"error_type": error_type},
                        )
                    )

        # Compute duration.
        duration_ms = 0.0
        if start_ts is not None and end_ts is not None:
            duration_ms = round((end_ts - start_ts) * 1000, 2)

        # Count user turns.
        num_turns = sum(1 for s in steps if s.source == "user")

        # De-duplicate sub_agents list while preserving order.
        seen_sa: set[str] = set()
        unique_sub_agents: list[str] = []
        for sa in sub_agents_invoked:
            if sa not in seen_sa:
                seen_sa.add(sa)
                unique_sub_agents.append(sa)

        metrics = TrajectoryMetrics(
            total_prompt_tokens=total_input_tokens,
            total_completion_tokens=total_output_tokens,
            total_cached_tokens=0,
            total_cost_usd=round(total_cost, 6),
            total_steps=len(steps),
            extra=TrajectoryMetricsExtra(
                duration_ms=duration_ms,
                num_turns=num_turns,
                agent_name=agent_name,
                tools_used=tools_used,
                sub_agents_invoked=unique_sub_agents,
            ),
        )

        return cls(
            schema_version=SCHEMA_VERSION,
            session_id=session_id or str(uuid.uuid4()),
            agent=AgentInfo(name=agent_name, version=agent_version, model_name=model_name),
            steps=steps,
            final_metrics=metrics,
        )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


class _ToolSpanState:
    """Mutable tracking state for an in-flight tool call (not part of the public API)."""

    __slots__ = ("name", "arguments", "start_time")

    def __init__(self, name: str, arguments: dict[str, Any], start_time: float) -> None:
        self.name = name
        self.arguments = arguments
        self.start_time = start_time


def _event_iso_ts(event: Event) -> str:
    """Return an ISO 8601 timestamp string for an event."""
    if event.timestamp is not None:
        return event.timestamp.isoformat()
    return datetime.now(timezone.utc).isoformat()


def _iso_now() -> str:
    """Return the current UTC time as an ISO 8601 string."""
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Trajectory collector — the primary public API
# ---------------------------------------------------------------------------


class TrajectoryCollector:
    """Accumulates trajectory steps during agent execution.

    This is the recommended way to build an ``AgentTrajectory``.  Call the
    ``add_*`` helpers as execution progresses, then call ``finalize()`` once
    the run is complete to produce an immutable trajectory.

    Example::

        collector = TrajectoryCollector(agent_name="MainAgent", model="openai/gpt-4o")
        collector.add_user_message("What meetings do I have today?")
        collector.add_tool_call("get_meetings", {"date": "2026-04-03"}, result="...", duration_ms=450)
        collector.add_agent_response("You have 3 meetings today.")
        trajectory = collector.finalize(tokens_in=2500, tokens_out=800, cost=0.0245)
    """

    def __init__(
        self,
        agent_name: str,
        *,
        model: str | None = None,
        agent_version: str = "1.0.0",
        session_id: str | None = None,
    ) -> None:
        self._agent_name = agent_name
        self._model = model
        self._agent_version = agent_version
        self._session_id = session_id or str(uuid.uuid4())
        self._steps: list[TrajectoryStep] = []
        self._step_counter = 0
        self._tools_used: list[str] = []
        self._sub_agents_invoked: list[str] = []
        self._start_time = time.monotonic()
        self._finalized = False

    # ------------------------------------------------------------------
    # Step builders
    # ------------------------------------------------------------------

    def add_user_message(self, message: str, *, timestamp: str | None = None) -> TrajectoryStep:
        """Record a user message step."""
        self._check_not_finalized()
        step = self._make_step(source="user", message=message, timestamp=timestamp)
        self._steps.append(step)
        return step

    def add_agent_response(
        self,
        message: str,
        *,
        reasoning_content: str | None = None,
        model_name: str | None = None,
        timestamp: str | None = None,
    ) -> TrajectoryStep:
        """Record an agent response step."""
        self._check_not_finalized()
        step = self._make_step(
            source="agent",
            message=message,
            reasoning_content=reasoning_content,
            model_name=model_name or self._model,
            timestamp=timestamp,
        )
        self._steps.append(step)
        return step

    def add_tool_call(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        result: str = "",
        duration_ms: float = 0.0,
        status: ToolCallStatus = "success",
        observation: dict[str, Any] | None = None,
        model_name: str | None = None,
        timestamp: str | None = None,
    ) -> TrajectoryStep:
        """Record a tool invocation step.

        A single step may contain one tool call.  For parallel tool calls, add
        them via ``add_tool_calls`` (plural) instead.
        """
        self._check_not_finalized()
        record = ToolCallRecord(
            name=name,
            arguments=arguments or {},
            result=result,
            duration_ms=duration_ms,
            status=status,
        )
        if name not in self._tools_used:
            self._tools_used.append(name)
        step = self._make_step(
            source="tool",
            tool_calls=[record],
            observation=observation,
            model_name=model_name or self._model,
            timestamp=timestamp,
        )
        self._steps.append(step)
        return step

    def add_tool_calls(
        self,
        calls: list[ToolCallRecord],
        *,
        observation: dict[str, Any] | None = None,
        model_name: str | None = None,
        timestamp: str | None = None,
    ) -> TrajectoryStep:
        """Record a step with multiple parallel tool invocations."""
        self._check_not_finalized()
        for record in calls:
            if record.name not in self._tools_used:
                self._tools_used.append(record.name)
        step = self._make_step(
            source="agent",
            tool_calls=calls,
            observation=observation,
            model_name=model_name or self._model,
            timestamp=timestamp,
        )
        self._steps.append(step)
        return step

    def add_sub_agent_invocation(
        self,
        agent_name: str,
        message: str | None = None,
        *,
        model_name: str | None = None,
        timestamp: str | None = None,
    ) -> TrajectoryStep:
        """Record a sub-agent invocation step."""
        self._check_not_finalized()
        if agent_name not in self._sub_agents_invoked:
            self._sub_agents_invoked.append(agent_name)
        step = self._make_step(
            source="sub_agent",
            message=message or f"Invoking sub-agent: {agent_name}",
            model_name=model_name or self._model,
            timestamp=timestamp,
        )
        self._steps.append(step)
        return step

    def add_system_message(
        self,
        message: str,
        *,
        observation: dict[str, Any] | None = None,
        timestamp: str | None = None,
    ) -> TrajectoryStep:
        """Record a system-level message (e.g. errors, cancellations)."""
        self._check_not_finalized()
        step = self._make_step(source="system", message=message, observation=observation, timestamp=timestamp)
        self._steps.append(step)
        return step

    # ------------------------------------------------------------------
    # Finalization
    # ------------------------------------------------------------------

    def finalize(
        self,
        *,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cached_tokens: int = 0,
        cost: float = 0.0,
    ) -> AgentTrajectory:
        """Produce an immutable ``AgentTrajectory`` from the collected steps.

        After calling ``finalize()`` no further steps can be added.

        Args:
            tokens_in: Total prompt / input tokens.
            tokens_out: Total completion / output tokens.
            cached_tokens: Total cached tokens (if provider reports them).
            cost: Total estimated cost in USD.
        """
        self._finalized = True
        duration_ms = round((time.monotonic() - self._start_time) * 1000, 2)
        num_turns = sum(1 for s in self._steps if s.source == "user")

        metrics = TrajectoryMetrics(
            total_prompt_tokens=tokens_in,
            total_completion_tokens=tokens_out,
            total_cached_tokens=cached_tokens,
            total_cost_usd=round(cost, 6),
            total_steps=len(self._steps),
            extra=TrajectoryMetricsExtra(
                duration_ms=duration_ms,
                num_turns=num_turns,
                agent_name=self._agent_name,
                tools_used=list(self._tools_used),
                sub_agents_invoked=list(self._sub_agents_invoked),
            ),
        )

        return AgentTrajectory(
            schema_version=SCHEMA_VERSION,
            session_id=self._session_id,
            agent=AgentInfo(name=self._agent_name, version=self._agent_version, model_name=self._model),
            steps=list(self._steps),
            final_metrics=metrics,
        )

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    @property
    def step_count(self) -> int:
        """Number of steps recorded so far."""
        return len(self._steps)

    @property
    def session_id(self) -> str:
        """Session ID for this trajectory."""
        return self._session_id

    @property
    def is_finalized(self) -> bool:
        """Whether ``finalize()`` has been called."""
        return self._finalized

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _make_step(
        self,
        source: StepSource,
        *,
        message: str | None = None,
        tool_calls: list[ToolCallRecord] | None = None,
        observation: dict[str, Any] | None = None,
        reasoning_content: str | None = None,
        model_name: str | None = None,
        timestamp: str | None = None,
    ) -> TrajectoryStep:
        self._step_counter += 1
        return TrajectoryStep(
            step_id=self._step_counter,
            timestamp=timestamp or _iso_now(),
            source=source,
            message=message,
            tool_calls=tool_calls,
            observation=observation,
            reasoning_content=reasoning_content,
            model_name=model_name,
        )

    def _check_not_finalized(self) -> None:
        if self._finalized:
            raise RuntimeError("Cannot add steps to a finalized TrajectoryCollector. Create a new collector instead.")
