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
- Use `email_threads(record_id=...)` or `email_threads(account_id=...)` for conversation/thread views
- Use `email_id` from tool results when calling `get_email(email_id=...)`
- Use `draft_email` for composing new emails or replies; use `send_email` only when the user explicitly asks to send now
- Use `manage_email(action=..., message_id=...)` for inbox actions (read/unread, star/unstar, trash/restore)
- Use `rep_ids=['self']` for the current user, explicit rep IDs for specific books, and `rep_ids=['all']` for managed-team books
- Use `linked_only=True` when the user asks for account-linked email only
- When drafting for user review, emit a <draft_email> artifact
</emails_routing>

<emails_output>
- When listing 4+ emails, use the UI payload table syntax:
  `<table data='[{"email_id":"...","subject":"...","from":"a@b.com","to":"c@d.com","direction":"INBOUND","timestamp":"ISO"}]' columns='["email_id","subject","from","to","direction","timestamp"]' />`
- Do not emit raw HTML tables or markdown pipe tables
- If there are zero emails, say that clearly in plain text and do not emit a table
- When showing a single email detail, include subject, from, to, cc, bcc, timestamp, and body
- IDs (email_id, message_id) must come from tool results — never fabricate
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
    description="Handles email search, threads, drafting, and sending.",
    system_prompt=EMAILS_PROMPT,
    enable_reflection=True,
    icon="gmail",
    icon_type="custom",
    label="Email",
)
class EmailsAgent(SubAgent):
    """Handles email search, threads, drafting, and sending."""

    runtime_prompt_block_builders = {
        "available_skills": _build_emails_available_skills_block,
    }
