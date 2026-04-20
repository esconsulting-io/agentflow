"""Client-side hooks: observe and intervene mid-stream.

Hooks fire as the SDK drains the SSE stream. Returning `Block(reason=...)`:
- `PreToolUse`  cancels the in-flight tool call
- `OnApproval`  auto-denies the pending approval
- `OnEvent`/`PostToolUse`  drops the event from the downstream iterator

Returning `Allow()` or `None` lets the event pass through.
"""

from agentflow import AgentFlow, Block, RunOptions
from agentflow.events import ToolCallStarted
from agentflow.runs import HookContext


async def block_send_email(ctx: HookContext) -> Block | None:
    if isinstance(ctx.event, ToolCallStarted) and ctx.event.name == "send_email":
        return Block(reason="hook policy: emails disabled in this run")
    return None


async def auto_deny_approvals(_: HookContext) -> Block:
    return Block(reason="hook policy: auto-deny everything")


options = RunOptions(
    hooks={
        "PreToolUse": [block_send_email],
        "OnApproval": [auto_deny_approvals],
    },
)

with AgentFlow.from_profile("default") as client:
    agent_id = {a.name: a.id for a in client.agents.list()}["MainAgent"]
    result = client.agents.run(
        agent=agent_id,
        message="Send a test email to alice@example.com.",
        options=options,
    )
    print(result.text)
