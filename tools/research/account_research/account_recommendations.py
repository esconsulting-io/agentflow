"""
Account recommendation generator.

Runs a dedicated LLM pass over the account's CRM context (meetings, emails,
Salesforce fields, initiatives) to produce relationship/customer-success
recommendations, then persists them as first-class entities in the Core API via
the ``upsertGeneratedRecommendations`` mutation.

Unlike ``account_summary`` (which produces a summary only), this tool is the
source of truth for persisted, assignable recommendations.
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
from tools.internal.field_writer import read_account_field, write_account_field
from tools.research.account_research._contracts import RECOMMENDATION_TYPES, AccountId, require_account_id
from tools.research.account_research.sources._utils import is_cache_fresh

logger = get_logger()

_TOOL_NAME = "generate_account_recommendations"
_RECOMMENDATION_SOURCE = "agent"

# Freshness gate: skip regenerating (a fresh LLM pass + re-upsert) when a recent
# generation already ran for the account. Mirrors ``account_summary``'s cache —
# the payload and its timestamp are stored in account custom fields. The daily
# scheduled job forces regeneration; on-demand/chat callers honor the gate.
RECOMMENDATIONS_CACHE_MAX_AGE_DAYS = 7
_RECOMMENDATIONS_FIELD = "account_recommendations"
_RECOMMENDATIONS_GENERATED_AT_FIELD = "account_recommendations_generated_at"
_FIELD_IO_ERRORS = (ToolError, RuntimeError, ValueError, KeyError, TypeError, ConnectionError, TimeoutError)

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

Produce 0-3 recommendations, only where the provided data supports a concrete next action.
If the account data is too thin to ground a real recommendation, return an empty array — do not invent one.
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
    require_approval=True,
)
def generate_account_recommendations(
    account_id: AccountId,
    force_refresh: bool = False,
) -> AwaitableToolStream:
    """
    Generate fresh, persisted recommendations for an account.

    Runs an LLM pass over the account's CRM context and saves the results as
    first-class recommendation entities in the Core API. The Core API assigns
    each recommendation to the account's owner(s). Emit the result as an
    ``<account_recommendations ref="CACHE_ID" />`` artifact tag.

    Returns cached results when a recent generation exists unless force_refresh
    is True. An account with no groundable next action is a valid outcome: the
    tool returns an empty ``recommendations`` list and persists nothing.

    Args:
        account_id: The Syncly account ID.
        force_refresh: Skip the freshness gate and regenerate.
    """
    return AwaitableToolStream(
        lambda: _generate_recommendations_stream(account_id=account_id, force_refresh=force_refresh)
    )


async def generate_recommendations_for_account(account_id: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Generate and persist recommendations for one account in the current context.

    Awaits the generator tool and returns its final payload
    (``account_id`` / ``account_name`` / ``recommendations``). Tenant and auth
    context (system context for headless runs, where the Core API assigns each
    recommendation to the account owner) must already be established by the
    caller. Shared by the scheduled ``recommendation_generation`` handler (which
    honors the freshness gate, so already-fresh accounts short-circuit) and the
    on-demand generate endpoint (which forces regeneration) so both run identical
    logic; the caller chooses caching via ``force_refresh``.
    """
    account_id = require_account_id(account_id, tool_name=_TOOL_NAME)
    result = await generate_account_recommendations(account_id=account_id, force_refresh=force_refresh)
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
    force_refresh: bool,
) -> AsyncIterator[ToolProgress | dict[str, Any]]:
    account_id = require_account_id(account_id, tool_name=_TOOL_NAME)

    if not force_refresh:
        yield ToolProgress(phase="checking_cache", status="Checking for recent recommendations")
        cached_payload = await _read_cached_recommendations(account_id)
        if cached_payload is not None:
            yield ToolProgress(phase="cached", status="Using recent recommendations")
            yield cached_payload
            return

    yield ToolProgress(phase="loading_context", status="Loading account activity and CRM context")
    gql_data = await _execute_generator_graphql(
        operation_name="AccountSummaryPrompt",
        query=RECOMMENDATIONS_PROMPT_QUERY,
        variables={"accountId": account_id},
        account_id=account_id,
        failure_message="Failed to load account context for recommendations",
        error_type="READ_FAILED",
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

    generated_at = datetime.now(timezone.utc).isoformat()
    payload: dict[str, Any] = {
        "account_id": canonical_account_id,
        "account_name": account_name,
        "recommendations": saved,
        "generated_at": generated_at,
    }
    await _write_recommendations_cache(payload)

    yield ToolProgress(phase="complete", status="Recommendations ready")
    yield payload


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
    if not isinstance(recommendations, list):
        raise ToolError(
            f"LLM returned a non-list recommendations field for account {account_id}.",
            tool_name=_TOOL_NAME,
            error_type="PARSE_ERROR",
        )
    # An empty list is a valid, trustworthy outcome: the account data was too
    # thin to ground a real next action, so the model returned nothing rather
    # than inventing one. Callers persist nothing and surface ``[]``.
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
    # An empty recommendation set is still authoritative: Core uses it to clear
    # any prior generated recommendations for this account/source.
    response = await _execute_generator_graphql(
        operation_name="UpsertGeneratedRecommendations",
        query=UPSERT_RECOMMENDATIONS_MUTATION,
        variables={
            "input": {
                "accountId": account_id,
                "source": _RECOMMENDATION_SOURCE,
                "recommendations": recommendations,
            }
        },
        account_id=account_id,
        failure_message="Failed to persist account recommendations",
        error_type="WRITE_FAILED",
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
    # has no resolvable owner — a valid no-op). Flatten the nested
    # recommendationType into a scalar ``type`` so the artifact summarizer renders
    # without re-querying, then collapse the per-owner fan-out back to one row per
    # logical recommendation: the multiplied rows are an owner-assignment detail
    # the chat surface must not expose, or the user sees "6 items" (and duplicate
    # previews) for 3 recommendations and the agent over-counts them in prose.
    flattened = [_flatten_persisted(entity, account_id=account_id) for entity in persisted]
    return _dedupe_fanned_out_recommendations(flattened)


async def _execute_generator_graphql(
    *,
    operation_name: str,
    query: str,
    variables: dict[str, Any],
    account_id: str,
    failure_message: str,
    error_type: str,
) -> dict[str, Any] | None:
    try:
        return await execute_graphql(
            operation_name,
            query,
            variables,
            tool_name=_TOOL_NAME,
            prefer_internal_auth=True,
        )
    except Exception as e:
        error_msg = redact_text(str(e), max_chars=500)
        logger.error(
            "GraphQL operation failed while generating account recommendations",
            event="account_recommendations.graphql_failed",
            data={"operation_name": operation_name, "account_id": account_id, "error": error_msg},
        )
        raise ToolError(
            f"{failure_message} for account {account_id}: {error_msg}",
            tool_name=_TOOL_NAME,
            error_type=error_type,
        ) from e


def _dedupe_fanned_out_recommendations(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse owner-fanned-out rows to one entry per logical recommendation.

    Each fanned-out copy carries identical content with only the ``uuid`` differing
    per owner, so two rows with the same content are the same recommendation. Keep
    the first occurrence (preserving order and a stable ``uuid`` for task actions).
    """
    seen: set[tuple[Any, ...]] = set()
    unique: list[dict[str, Any]] = []
    for row in rows:
        signature = (
            row.get("title"),
            row.get("description"),
            row.get("type"),
            row.get("customType"),
            row.get("proposedAction"),
        )
        if signature in seen:
            continue
        seen.add(signature)
        unique.append(row)

    collapsed = len(rows) - len(unique)
    if collapsed:
        logger.debug(
            f"Collapsed {collapsed} owner-fanned-out recommendation row(s) into {len(unique)} unique",
            event="recommendations.dedupe_fanned_out",
            data={"input_rows": len(rows), "unique_rows": len(unique), "collapsed": collapsed},
        )
    return unique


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


async def _write_recommendations_cache(payload: dict[str, Any]) -> None:
    """Persist the generation result + timestamp to account fields for the freshness gate.

    Mirrors ``account_summary``: a write failure (e.g. the custom field is not
    defined for the tenant) is logged and tolerated — the gate simply degrades
    to always-regenerate rather than failing the generation that already ran.
    """
    account_id = payload["account_id"]
    generated_at = payload["generated_at"]
    try:
        await write_account_field(account_id, _RECOMMENDATIONS_FIELD, json.dumps(payload), tool_name=_TOOL_NAME)
        await write_account_field(account_id, _RECOMMENDATIONS_GENERATED_AT_FIELD, generated_at, tool_name=_TOOL_NAME)
    except _FIELD_IO_ERRORS as e:
        logger.warning(f"Failed to persist recommendations cache for {account_id}: {e}")


async def _read_cached_recommendations(account_id: str) -> dict[str, Any] | None:
    """Return a fresh cached generation result, or None to trigger regeneration.

    A missing field, malformed payload, or a stale timestamp is a cache miss
    (None), so the caller regenerates. An empty ``recommendations`` list is a
    valid cache hit — it records "nothing to recommend" so a thin account is not
    re-run on every open within the TTL.
    """
    try:
        cached = await read_account_field(account_id, _RECOMMENDATIONS_FIELD, tool_name=_TOOL_NAME)
    except _FIELD_IO_ERRORS as e:
        logger.warning(f"Failed to read cached recommendations for {account_id}: {e}")
        return None
    if not cached:
        return None
    parsed = safe_json_loads(cached, fallback=None)
    if not isinstance(parsed, dict):
        return None

    recommendations = parsed.get("recommendations")
    # Shape guard only — trust the persisted payload, mirroring the sibling cache
    # readers (account_summary / company_news) and the fresh path, which returns
    # _flatten_persisted output without re-validating. Re-validating here against
    # the stricter _validate_recommendation contract would diverge from the fresh
    # path and could reject a Core-API-echoed item on every read, busting the
    # gate into perpetual regeneration.
    if not isinstance(recommendations, list) or not all(isinstance(item, dict) for item in recommendations):
        return None
    try:
        cached_account_id = require_account_id(parsed.get("account_id"), tool_name=_TOOL_NAME)
    except ToolError:
        return None
    account_name = parsed.get("account_name")
    if not isinstance(account_name, str) or not account_name.strip():
        return None

    try:
        generated_at = await read_account_field(account_id, _RECOMMENDATIONS_GENERATED_AT_FIELD, tool_name=_TOOL_NAME)
    except _FIELD_IO_ERRORS as e:
        logger.warning(f"Failed to read cached recommendations timestamp for {account_id}: {e}")
        return None
    generated_at = generated_at or parsed.get("generated_at")
    if not is_cache_fresh(generated_at, max_age_days=RECOMMENDATIONS_CACHE_MAX_AGE_DAYS):
        return None

    return {
        "account_id": cached_account_id,
        "account_name": account_name.strip(),
        "recommendations": recommendations,
        "generated_at": generated_at or "",
        "cached": True,
    }
