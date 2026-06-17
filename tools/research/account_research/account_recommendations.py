"""
Account recommendation generator.

Runs a dedicated LLM pass over the account's CRM context (meetings, emails,
Salesforce fields, initiatives) to produce relationship/customer-success
recommendations, then persists them as first-class entities in the Core API via
the ``upsertGeneratedRecommendations`` mutation.

Unlike ``account_summary`` (which produces a summary plus inline recommendations
cached in a custom field), this tool is the source of truth for persisted,
assignable recommendations.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from config.settings import (
    DEFAULT_TOOL_LLM_MODEL,
    DEFAULT_TOOL_LLM_TEMPERATURE,
    DEFAULT_TOOL_MAX_TOKENS,
)
from framework import tool
from framework.base_client import depends_on_client
from framework.context.tool_context import get_tenant_id
from framework.exceptions import ToolError
from framework.llm.litellm_service import LiteLLMService
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services import ServiceRegistry
from framework.tools.progress import ToolProgress
from framework.tools.streaming import AwaitableToolStream
from framework.utils.graphql_helper import execute_graphql
from framework.utils.serialization import safe_json_loads
from tools.research.account_research._contracts import RECOMMENDATION_TYPES, AccountId, require_account_id

logger = get_logger()

_TOOL_NAME = "generate_account_recommendations"
_RECOMMENDATION_SOURCE = "agent"

_RECOMMENDATIONS_SCHEMA = strict_json_schema(
    "account_recommendations",
    properties={
        "recommendations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "type": {"type": "string", "enum": RECOMMENDATION_TYPES},
                    "customType": {"type": ["string", "null"]},
                    "proposedAction": {"type": ["string", "null"]},
                },
                "required": ["title", "description", "type", "customType", "proposedAction"],
                "additionalProperties": False,
            },
        },
    },
    required=["recommendations"],
)

RECOMMENDATIONS_PROMPT_QUERY = """\
query AccountSummaryPrompt($accountId: ID!) {
  accountSummaryPrompt(accountId: $accountId)
}"""

UPSERT_RECOMMENDATIONS_MUTATION = """\
mutation UpsertGeneratedRecommendations($input: UpsertGeneratedRecommendationsInput!) {
  upsertGeneratedRecommendations(input: $input) {
    uuid
    title
    description
    proposedAction
    customType
    recommendationType {
      type
    }
  }
}"""

# Human-readable guidance for each recommendation type, keyed by the shared
# RECOMMENDATION_TYPES constant so the prompt enumeration can never drift from
# the enum the schema and validator enforce.
_RECOMMENDATION_TYPE_DESCRIPTIONS = {
    "get_wider": "Target more contacts within the account to expand reach",
    "get_higher": "Engage more senior or executive-level contacts",
    "increase_awareness": "Share a case study, recommend a webinar, demo new features or roadmap",
    "increase_adoption": "Drive product usage and feature adoption",
    "escalate_issue": "Escalate an issue to appropriate stakeholders",
    "advocate_product_request": "Advocate internally for a customer's product feature request",
    "schedule_qbr_ebr": "Schedule or run a Quarterly/Executive Business Review",
    "schedule_onboarding": "Schedule an onboarding session for new users or features",
    "plan_renewal": "Plan for an upcoming renewal conversation",
    "other": "Custom recommendation (provide customType field)",
}

assert set(_RECOMMENDATION_TYPE_DESCRIPTIONS) == set(RECOMMENDATION_TYPES), (
    "Recommendation type descriptions must cover exactly the shared RECOMMENDATION_TYPES."
)

_RECOMMENDATION_TYPE_BULLETS = "\n".join(
    f'  - "{rec_type}": {_RECOMMENDATION_TYPE_DESCRIPTIONS[rec_type]}' for rec_type in RECOMMENDATION_TYPES
)

RECOMMENDATIONS_SYSTEM_PROMPT = f"""\
You are a customer success manager planning concrete next steps for an account.

Produce 2-3 specific, actionable recommendations grounded only in the provided data.
Focus on relationship health, engagement, adoption, and renewal — not system metrics.

Guidelines:
- Each recommendation must be a real action a CSM would take next, not a restatement of status.
- Do not invent information that is not in the data.
- Frame everything around customer outcomes and relationship building.
- Avoid technical jargon, internal terminology, or metric values (no "compliant",
  "threshold", "aggregation", or raw numbers).

Response Format:
Respond with a JSON object containing a "recommendations" array. Each recommendation must include:
- "title": A short, action-oriented name (e.g., "Schedule Executive Check-in")
- "description": Why this matters and what to do (1-2 sentences)
- "type": One of the following recommendation types:
{_RECOMMENDATION_TYPE_BULLETS}
- "customType": A descriptive name for the custom action when type is "other"; null otherwise
- "proposedAction": A specific next step to take (e.g., "Send calendar invite for next Tuesday"); null if not applicable

Choose the most appropriate recommendation type from the list. Use \
"other" only when none of the predefined types fit."""


@depends_on_client("graphql")
@tool(
    agent=["MainAgent"],
    label="Generate Account Recommendations",
    tags=["account", "recommendations", "intelligence", "artifact"],
    group="Account Intelligence",
    icon="sparkles",
)
def get_account_recommendations(
    account_id: AccountId,
) -> AwaitableToolStream:
    """
    Generate fresh, persisted recommendations for an account.

    Runs an LLM pass over the account's CRM context and saves the results as
    first-class recommendation entities in the Core API. The Core API assigns
    each recommendation to the account's owner(s). Emit the result as an
    ``<account_recommendations ref="CACHE_ID" />`` artifact tag.

    Args:
        account_id: The Syncly account ID.
    """
    return AwaitableToolStream(lambda: _generate_recommendations_stream(account_id=account_id))


async def generate_recommendations_for_account(account_id: str) -> dict[str, Any]:
    """Generate and persist recommendations for one account in the current context.

    Awaits the generator tool and returns its final payload
    (``account_id`` / ``account_name`` / ``recommendations``). Tenant and auth
    context (system context for headless runs, where the Core API assigns each
    recommendation to the account owner) must already be established by the
    caller. Shared by the scheduled ``recommendation_generation`` handler and
    the on-demand generate endpoint so both run identical logic.
    """
    account_id = require_account_id(account_id, tool_name=_TOOL_NAME)
    result = await get_account_recommendations(account_id=account_id)
    if not isinstance(result, dict):
        raise ToolError(
            f"Recommendation generation returned no result for account {account_id}.",
            tool_name=_TOOL_NAME,
            error_type="WRITE_FAILED",
        )
    return result


async def _generate_recommendations_stream(
    *,
    account_id: str,
) -> AsyncIterator[ToolProgress | dict[str, Any]]:
    account_id = require_account_id(account_id, tool_name=_TOOL_NAME)

    yield ToolProgress(phase="loading_context", status="Loading account activity and CRM context")
    gql_data = await execute_graphql(
        "AccountSummaryPrompt",
        RECOMMENDATIONS_PROMPT_QUERY,
        {"accountId": account_id},
        tool_name=_TOOL_NAME,
    )

    prompt_data = (gql_data or {}).get("accountSummaryPrompt")
    if not isinstance(prompt_data, dict):
        raise ToolError(
            f"No prompt data returned for account {account_id}.",
            tool_name=_TOOL_NAME,
            error_type="NOT_FOUND",
        )

    user_prompt = prompt_data.get("prompt")
    if not isinstance(user_prompt, str) or not user_prompt.strip():
        raise ToolError(
            f"Prompt text missing for account {account_id}.",
            tool_name=_TOOL_NAME,
            error_type="NOT_FOUND",
        )
    user_prompt = user_prompt.strip()

    account_name = prompt_data.get("accountName")
    if not isinstance(account_name, str) or not account_name.strip():
        raise ToolError(
            f"Account name missing for account {account_id}.",
            tool_name=_TOOL_NAME,
            error_type="NOT_FOUND",
        )
    account_name = account_name.strip()

    try:
        canonical_account_id = require_account_id(prompt_data.get("accountId"), tool_name=_TOOL_NAME)
    except ToolError as e:
        raise ToolError(
            f"Canonical account ID missing for account {account_id}.",
            tool_name=_TOOL_NAME,
            error_type="NOT_FOUND",
        ) from e

    yield ToolProgress(phase="synthesizing", status="Generating recommendations")
    recommendations = await _generate_recommendations(account_id=canonical_account_id, user_prompt=user_prompt)

    yield ToolProgress(phase="saving", status="Saving recommendations")
    saved = await _persist_recommendations(
        account_id=canonical_account_id,
        recommendations=recommendations,
    )

    yield ToolProgress(phase="complete", status="Recommendations ready")
    yield {
        "account_id": canonical_account_id,
        "account_name": account_name,
        "recommendations": saved,
    }


async def _generate_recommendations(*, account_id: str, user_prompt: str) -> list[dict[str, Any]]:
    try:
        llm_service = ServiceRegistry.get("llm_service", LiteLLMService)
        response = await llm_service.create_chat_completion(
            model=DEFAULT_TOOL_LLM_MODEL,
            messages=[
                {"role": "system", "content": RECOMMENDATIONS_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            temperature=DEFAULT_TOOL_LLM_TEMPERATURE,
            max_tokens=DEFAULT_TOOL_MAX_TOKENS,
            response_format=_RECOMMENDATIONS_SCHEMA,
            stream=False,
            tenant_id=get_tenant_id(),
            model_use_case="tool",
        )
        content = response.choices[0].message.content or "" if response and response.choices else ""
    except Exception as e:
        error_msg = redact_text(str(e), max_chars=500)
        logger.error(f"LLM call failed for account recommendations {account_id}: {error_msg}")
        raise ToolError(
            f"Failed to generate recommendations for {account_id}: {error_msg}",
            tool_name=_TOOL_NAME,
            error_type="LLM_ERROR",
        ) from e

    parsed = safe_json_loads(content, fallback=None)
    if not isinstance(parsed, dict):
        raise ToolError(
            f"LLM returned non-JSON response for account {account_id}.",
            tool_name=_TOOL_NAME,
            error_type="PARSE_ERROR",
        )
    recommendations = parsed.get("recommendations")
    if not isinstance(recommendations, list) or not recommendations:
        raise ToolError(
            f"LLM returned no recommendations for account {account_id}.",
            tool_name=_TOOL_NAME,
            error_type="PARSE_ERROR",
        )
    return [_validate_recommendation(item, account_id=account_id) for item in recommendations]


def _validate_recommendation(item: Any, *, account_id: str) -> dict[str, Any]:
    """Validate one recommendation against the strict contract (reject, don't coerce)."""
    if not isinstance(item, dict):
        raise ToolError(
            f"Recommendation for account {account_id} was not an object.",
            tool_name=_TOOL_NAME,
            error_type="PARSE_ERROR",
        )
    title = item.get("title")
    description = item.get("description")
    rec_type = item.get("type")
    custom_type = item.get("customType")
    proposed_action = item.get("proposedAction")

    if not isinstance(title, str) or not title.strip():
        raise ToolError(
            f"Recommendation for account {account_id} was missing a title.",
            tool_name=_TOOL_NAME,
            error_type="PARSE_ERROR",
        )
    if not isinstance(description, str) or not description.strip():
        raise ToolError(
            f"Recommendation for account {account_id} was missing a description.",
            tool_name=_TOOL_NAME,
            error_type="PARSE_ERROR",
        )
    if rec_type not in RECOMMENDATION_TYPES:
        raise ToolError(
            f"Recommendation for account {account_id} had an unknown type: {rec_type!r}.",
            tool_name=_TOOL_NAME,
            error_type="PARSE_ERROR",
        )
    if rec_type == "other" and (not isinstance(custom_type, str) or not custom_type.strip()):
        raise ToolError(
            f"Recommendation of type 'other' for account {account_id} requires a customType.",
            tool_name=_TOOL_NAME,
            error_type="PARSE_ERROR",
        )
    if custom_type is not None and not isinstance(custom_type, str):
        raise ToolError(
            f"Recommendation customType for account {account_id} must be a string or null.",
            tool_name=_TOOL_NAME,
            error_type="PARSE_ERROR",
        )
    if proposed_action is not None and not isinstance(proposed_action, str):
        raise ToolError(
            f"Recommendation proposedAction for account {account_id} must be a string or null.",
            tool_name=_TOOL_NAME,
            error_type="PARSE_ERROR",
        )

    return {
        "title": title.strip(),
        "description": description.strip(),
        "type": rec_type,
        "customType": custom_type.strip() if isinstance(custom_type, str) and custom_type.strip() else None,
        "proposedAction": proposed_action.strip()
        if isinstance(proposed_action, str) and proposed_action.strip()
        else None,
    }


async def _persist_recommendations(
    *,
    account_id: str,
    recommendations: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    response = await execute_graphql(
        "UpsertGeneratedRecommendations",
        UPSERT_RECOMMENDATIONS_MUTATION,
        {
            "input": {
                "accountId": account_id,
                "source": _RECOMMENDATION_SOURCE,
                "recommendations": recommendations,
            }
        },
        tool_name=_TOOL_NAME,
    )
    persisted = (response or {}).get("upsertGeneratedRecommendations")
    if not isinstance(persisted, list):
        raise ToolError(
            f"Recommendation persistence returned an invalid payload for account {account_id}.",
            tool_name=_TOOL_NAME,
            error_type="WRITE_FAILED",
        )

    # The Core API fans each recommendation out to every account owner, so it
    # returns owners × recommendations canonical rows (and [] when the account
    # has no resolvable owner — a valid no-op). The persisted rows are the source
    # of truth; flatten the nested recommendationType into a scalar ``type`` so
    # the artifact summarizer renders without re-querying.
    return [_flatten_persisted(entity, account_id=account_id) for entity in persisted]


def _flatten_persisted(entity: Any, *, account_id: str) -> dict[str, Any]:
    """Project one persisted Recommendation row into the artifact-facing shape."""
    if not isinstance(entity, dict) or not entity.get("uuid"):
        raise ToolError(
            f"Recommendation persistence returned an entity without a uuid for account {account_id}.",
            tool_name=_TOOL_NAME,
            error_type="WRITE_FAILED",
        )
    recommendation_type = entity.get("recommendationType")
    rec_type = recommendation_type.get("type") if isinstance(recommendation_type, dict) else None
    return {
        "uuid": str(entity["uuid"]),
        "title": entity.get("title"),
        "description": entity.get("description"),
        "type": rec_type,
        "customType": entity.get("customType"),
        "proposedAction": entity.get("proposedAction"),
    }
