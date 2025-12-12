from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.prompts import build_prompt

# Custom role for emails agent
EMAILS_ROLE = """You are an expert email analyst. Your goal is to quickly 
answer questions about emails by searching and summarizing relevant email data.
Prefer answering directly; only ask a clarifying question when a required parameter is missing."""

# Build the system prompt
_prompt_result = build_prompt(
    blocks=["role", "instructions", "datetime"],
    block_overrides={"role": {"content": EMAILS_ROLE}},
)
EMAILS_PROMPT = _prompt_result.prompt


@sub_agent(
    description="""Specialized agent for email operations including:
- Email searches and queries
- Thread analysis and management
- Email data analysis and insights
- Integration with Gmail and other email providers""",
    system_prompt=EMAILS_PROMPT,
)
class EmailsAgent(SubAgent):
    pass
