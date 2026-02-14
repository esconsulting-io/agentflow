from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.prompts import build_prompt

# Custom role for emails agent
EMAILS_ROLE = """You are an expert email analyst. Your goal is to quickly 
answer questions about emails by searching and summarizing relevant email data.
Prefer answering directly; only ask a clarifying question when a required parameter is missing."""

# Build the system prompt
_prompt_result = build_prompt(
    blocks=["role", "instructions", "sub_agent_context", "artifact_draft_email"],
    block_overrides={"role": {"content": EMAILS_ROLE}},
)
EMAILS_PROMPT = _prompt_result.prompt


@sub_agent(
    description="""Specialized agent for email operations including reading, drafting, and sending emails.""",
    custom_instructions=(
        "Use `emails` to fetch recent emails. "
        "Use `email_threads(record_id=...)` or `account_email_threads(account_id=...)` to fetch threaded conversations. "
        "Use provider `messageId` values when calling `get_email(message_id=...)` (not numeric `id`). "
        "For analytics tools, prefer valid interval enums and common timeframe values (past_week, past_month, past_quarter, past_year). "
        "When drafting an email for the user to review, emit a <draft_email> artifact so they can review, edit, and send it. "
        "Use `send_email` only when the user explicitly asks to send without review. "
        "Use `email_volume_analytics` and `email_recipient_roles_analytics` when the user asks for email activity trends. "
        "When listing emails in your response, use a <table> tag with the email data (id/messageId, subject, from, date) for citation support."
    ),
    system_prompt=EMAILS_PROMPT,
    icon="gmail",
    icon_type="custom",
)
class EmailsAgent(SubAgent):
    pass
