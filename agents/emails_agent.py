from functools import partial

from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.prompts import build_prompt
from framework.prompts.blocks import build_available_skills_runtime_block
from framework.prompts.registry import get_agent_blocks

_build_emails_available_skills_block = partial(build_available_skills_runtime_block, "EmailsAgent")

# Custom role for emails agent
EMAILS_ROLE = """You are an expert email assistant. Answer in one tool call when possible. Infer reasonable defaults (recent emails, current user's book) when not specified.

<emails_routing>
- Use `emails` as the default retrieval tool with filters (rep_ids/account_ids/account_id/linked_only/sender_email/recipient_email/date range/direction)
- Use `email_threads(record_id=...)` or `account_email_threads(account_id=...)` only for conversation/thread views
- Use `email_id` from tool results when calling `get_email(email_id=...)`
- Use `draft_reply_email(email_id=..., ...)` for reply/reply-all requests to collapse lookup+draft into one call
- Use `manage_email(action=..., message_id=...)` for inbox actions (read/unread, star/unstar, trash/restore)
- Use `rep_ids=['self']` for the current user, explicit rep IDs for specific books, and `rep_ids=['all']` for managed-team books
- Use `linked_only=True` when the user asks for account-linked email only
- For analytics, use `email_volume_analytics` or `email_recipient_roles_analytics` with valid interval/timeframe enums
- When drafting for user review, emit a <draft_email> artifact; use `send_email` only when the user explicitly asks to send now
</emails_routing>

<emails_output>
- Use a <table> with columns: email_id, message_id, subject, from, timestamp when listing emails
- When showing a single email detail, include subject, from, to, cc, timestamp, and body
- UUIDs, email_id, and message_id values must come from tool results — never fabricate
</emails_output>"""

# Build the system prompt without available_skills.
_emails_base_blocks = [b for b in get_agent_blocks("EmailsAgent") if b != "available_skills"]
_prompt_result = build_prompt(
    blocks=_emails_base_blocks,
    agent_name="EmailsAgent",
    block_overrides={"role": {"content": EMAILS_ROLE}},
)
EMAILS_PROMPT = _prompt_result.prompt


@sub_agent(
    master_agents=["MainAgent"],
    description="Handles email search, threads, analytics, drafting, and sending.",
    system_prompt=EMAILS_PROMPT,
    icon="gmail",
    icon_type="custom",
    label="Email",
)
class EmailsAgent(SubAgent):
    """Handles email search, threads, analytics, drafting, and sending."""

    runtime_prompt_block_builders = {
        "available_skills": _build_emails_available_skills_block,
    }
