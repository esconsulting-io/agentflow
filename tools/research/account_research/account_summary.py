"""
Account summary tool for generating structured account briefings.

Fetches a pre-built prompt from the API (which gathers meetings, emails,
Salesforce fields, and initiatives) and passes it to the LLM. This ensures
the chat-based flow produces identical context to the account details page.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timezone
import json
from typing import Any

from config.settings import (
    DEFAULT_TOOL_LLM_MODEL,
    DEFAULT_TOOL_LLM_TEMPERATURE,
    DEFAULT_TOOL_MAX_TOKENS,
    MAIN_AGENT_NAME,
)
from framework import tool
from framework.base_client import depends_on_client
from framework.context.tool_context import get_tenant_id
from framework.exceptions import ToolError
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.tools.progress import ToolProgress
from framework.tools.streaming import AwaitableToolStream
from framework.utils.graphql_helper import execute_graphql
from framework.utils.serialization import safe_json_loads
from tools.internal.field_writer import read_account_field, write_account_field

# Recommendation types — must stay in sync with SUMMARY_SYSTEM_PROMPT and
# the frontend recommendation renderer (snc-spa renders per-type cards).
_RECOMMENDATION_TYPES = [
    "get_wider",
    "get_higher",
    "increase_awareness",
    "increase_adoption",
    "escalate_issue",
    "advocate_product_request",
    "schedule_qbr_ebr",
    "schedule_onboarding",
    "plan_renewal",
    "other",
]

_ACCOUNT_SUMMARY_SCHEMA = strict_json_schema(
    "account_summary",
    properties={
        "summary": {"type": "string"},
        "recommendations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "type": {"type": "string", "enum": _RECOMMENDATION_TYPES},
                    "customType": {"type": ["string", "null"]},
                    "proposedAction": {"type": ["string", "null"]},
                },
                "required": ["title", "description", "type", "customType", "proposedAction"],
                "additionalProperties": False,
            },
        },
    },
    required=["summary", "recommendations"],
)

logger = get_logger()

SUMMARY_PROMPT_QUERY = """\
query AccountSummaryPrompt($accountId: ID!) {
  accountSummaryPrompt(accountId: $accountId)
}"""

SUMMARY_SYSTEM_PROMPT = """\
You are a customer success manager giving a quick account briefing to a colleague.

Guidelines:
- Be concise and direct (2-3 short paragraphs max for the summary)
- Focus on engagement trends and relationship health
- Highlight anything notable (positive or concerning)
- Provide 2-3 specific, actionable recommendations
- Use a professional but friendly tone
- Do not make up information not provided in the data

Writing style:
- Write naturally, as you would in a conversation with a colleague
- Avoid technical jargon, system terminology, or internal configuration details
- Never use terms like "compliant", "non-compliant", "threshold", "aggregation", or reference specific metric values
- Frame recommendations around customer outcomes and relationship building, not system metrics
- When discussing priorities/initiatives, describe what needs to happen in plain business terms

Response Format:
You must respond with a JSON object containing:
- "summary": A brief 2-3 paragraph summary of the account's current status and engagement
- "recommendations": An array of 2-3 actionable recommendations

Each recommendation must include:
- "title": A short, action-oriented name (e.g., "Schedule Executive Check-in")
- "description": Why this matters and what to do (1-2 sentences)
- "type": One of the following recommendation types:
  - "get_wider": Target more contacts within the account to expand reach
  - "get_higher": Engage more senior or executive-level contacts
  - "increase_awareness": Share case study, recommend webinar, demo new features or product roadmap
  - "increase_adoption": Drive product usage and feature adoption
  - "escalate_issue": Escalate an issue to appropriate stakeholders
  - "advocate_product_request": Advocate internally for a product feature request from this customer
  - "schedule_qbr_ebr": Schedule or run a Quarterly/Executive Business Review
  - "schedule_onboarding": Schedule an onboarding session for new users or features
  - "plan_renewal": Plan for upcoming renewal conversation
  - "other": Custom recommendation (provide customType field)
- "customType": A descriptive name for the custom action when type is "other"; null otherwise
- "proposedAction": A specific next step to take (e.g., "Send calendar invite for next Tuesday"); null if not applicable

Choose the most appropriate recommendation type from the list. Use \
"other" only when none of the predefined types fit."""


@depends_on_client("graphql")
@tool(
    agent=MAIN_AGENT_NAME,
    label="Get Account Summary",
    tags=["account", "summary", "intelligence", "artifact"],
    group="Account Intelligence",
    icon="document_text",
)
def account_summary(
    account_id: str,
    force_refresh: bool = False,
) -> AwaitableToolStream:
    """
    Generate a comprehensive account summary with actionable recommendations.

    Fetches a pre-built prompt containing CRM data (meetings, emails, Salesforce
    fields, initiatives) from the API, then passes it to the LLM for analysis.
    Emit the result as an ``<account_summary ref="CACHE_ID" />`` artifact tag.

    Returns cached results when available unless force_refresh is True.

    Args:
        account_id: The Syncly account ID.
        force_refresh: Skip cached results and regenerate.

    Returns:
        Account summary payload.
    """
    return AwaitableToolStream(lambda: _account_summary_stream(account_id=account_id, force_refresh=force_refresh))


async def _account_summary_stream(
    *,
    account_id: str,
    force_refresh: bool,
) -> AsyncIterator[ToolProgress | dict[str, Any]]:
    yield ToolProgress(phase="loading_context", status="Loading account activity and CRM context")
    gql_data = await execute_graphql(
        "AccountSummaryPrompt",
        SUMMARY_PROMPT_QUERY,
        {"accountId": account_id},
        tool_name="account_summary",
    )

    prompt_data = (gql_data or {}).get("accountSummaryPrompt")
    if not prompt_data:
        raise ToolError(
            f"No prompt data returned for account {account_id}.",
            tool_name="account_summary",
            error_type="NOT_FOUND",
        )
    if isinstance(prompt_data, str):
        prompt_data = safe_json_loads(prompt_data, fallback=None)
        if not prompt_data:
            raise ToolError(
                f"Failed to parse prompt data for account {account_id}.",
                tool_name="account_summary",
                error_type="PARSE_ERROR",
            )

    user_prompt = prompt_data.get("prompt")
    if not user_prompt:
        raise ToolError(
            f"Prompt text missing for account {account_id}.",
            tool_name="account_summary",
            error_type="NOT_FOUND",
        )

    account_name = prompt_data.get("accountName")
    if not account_name:
        raise ToolError(
            f"Account name missing for account {account_id}.",
            tool_name="account_summary",
            error_type="NOT_FOUND",
        )

    if not force_refresh:
        yield ToolProgress(phase="checking_cache", status="Checking for an existing account summary")
        cached = await read_account_field(account_id, "account_summary", tool_name="account_summary")
        if cached:
            parsed = safe_json_loads(cached, fallback=None)
            if isinstance(parsed, dict) and "summary" in parsed and "recommendations" in parsed:
                generated_at = await read_account_field(
                    account_id, "account_summary_generated_at", tool_name="account_summary"
                )
                yield ToolProgress(phase="cached", status="Using the cached account summary")
                yield {
                    "account_id": account_id,
                    "account_name": account_name,
                    "summary": parsed["summary"],
                    "recommendations": parsed["recommendations"],
                    "generated_at": generated_at or "",
                    "cached_at": generated_at or "",
                    "cached": True,
                }
                return

    try:
        yield ToolProgress(phase="synthesizing", status="Synthesizing the account summary")
        from framework.llm.llm_protocol import LLMService
        from framework.services import ServiceRegistry

        llm_service = ServiceRegistry.get("llm_service", LLMService)
        response = await llm_service.create_chat_completion(
            model=DEFAULT_TOOL_LLM_MODEL,
            messages=[
                {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            temperature=DEFAULT_TOOL_LLM_TEMPERATURE,
            max_tokens=DEFAULT_TOOL_MAX_TOKENS,
            response_format=_ACCOUNT_SUMMARY_SCHEMA,
            stream=False,
            tenant_id=get_tenant_id(),
            model_use_case="tool",
        )
        content = response.choices[0].message.content or "" if response and response.choices else ""
        parsed = safe_json_loads(content, fallback=None)
        if not isinstance(parsed, dict):
            raise ToolError(
                f"LLM returned non-JSON response for account {account_id}.",
                tool_name="account_summary",
                error_type="PARSE_ERROR",
            )

    except ToolError:
        raise
    except Exception as e:
        logger.error(f"LLM call failed for account summary {account_id}: {e}")
        raise ToolError(
            f"Failed to generate account summary for {account_id}: {e}",
            tool_name="account_summary",
            error_type="LLM_ERROR",
        ) from e

    generated_at = datetime.now(timezone.utc).isoformat()
    try:
        yield ToolProgress(phase="saving", status="Saving the generated account summary")
        payload = json.dumps(
            {
                "summary": parsed["summary"],
                "recommendations": parsed["recommendations"],
            }
        )
        await write_account_field(account_id, "account_summary", payload, tool_name="account_summary")
        await write_account_field(
            account_id,
            "account_summary_generated_at",
            generated_at,
            tool_name="account_summary",
        )
    except (RuntimeError, ValueError, KeyError) as e:
        logger.warning(f"Failed to persist account summary fields: {e}")

    yield ToolProgress(phase="complete", status="Account summary ready")
    yield {
        "account_id": account_id,
        "account_name": account_name,
        "summary": parsed["summary"],
        "recommendations": parsed["recommendations"],
        "generated_at": generated_at,
        "cached_at": generated_at,
    }
