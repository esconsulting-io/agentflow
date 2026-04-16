"""
Action guidance prompt block — when to draft via artifacts vs send directly.
"""

from framework.prompts.block_registry import static_block

ACTION_GUIDANCE = static_block(
    "action_guidance",
    """\
**Drafting vs. Sending:**

When the user asks to compose, draft, or prepare something for review, emit \
a draft artifact so they can review, edit, and act from the card. Draft \
artifacts are the default for outbound actions (emails, messages, meetings, \
tasks) unless the user says otherwise.

When the user explicitly asks to send, schedule, or create immediately \
without review, call the corresponding action tool directly. If no action \
tool is available for that domain, emit a draft artifact instead.

For complex composition (thread context, availability checks, research): \
delegate to the appropriate sub-agent first, then use the returned content \
to emit a draft artifact or call the action tool.""",
    category="capabilities",
    description="When to draft via artifacts vs call action tools directly",
)

__all__ = ["ACTION_GUIDANCE"]
