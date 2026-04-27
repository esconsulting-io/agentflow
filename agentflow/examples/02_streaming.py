"""Stream typed events from a single agent run.

`client.agents.stream(...)` yields a discriminated `Event` union: pattern-match
on the concrete subtype to react to text chunks, tool calls, or approvals.
"""

from agentflow import AgentFlow
from agentflow.events import (
    ApprovalRequired,
    ErrorEvent,
    FinalResponse,
    TextDelta,
    ToolCallCompleted,
    ToolCallStarted,
)

with AgentFlow.from_profile("default") as client:
    agent_id = {a.name: a.id for a in client.agents.list()}["MainAgent"]
    for event in client.agents.stream(
        agent=agent_id,
        message="What's the weather in Paris?",
    ):
        if isinstance(event, TextDelta):
            print(event.text, end="", flush=True)
        elif isinstance(event, ToolCallStarted):
            print(f"\n→ tool {event.name}({event.arguments})")
        elif isinstance(event, ToolCallCompleted):
            print(f"  ← {event.name} ({event.duration_ms} ms)")
        elif isinstance(event, ApprovalRequired):
            print(f"\n[approval needed: {event.tool} id={event.approval_id}]")
        elif isinstance(event, ErrorEvent):
            print(f"\n[error] {event.message}")
        elif isinstance(event, FinalResponse):
            print()
