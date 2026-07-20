"""Shared account-research tool contracts."""

from __future__ import annotations

import re
from typing import Annotated, Any

from pydantic import Field

from framework.exceptions import ToolError

ACCOUNT_ID_PATTERN = (
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-"
    r"[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)

# Recommendation types used by the generate_account_recommendations generator.
# Must stay in sync with the Core API ``GeneratedRecommendationInput.type`` enum
# and the frontend per-type card renderer (snc-spa). ``other`` requires a
# ``customType`` description.
RECOMMENDATION_TYPES = [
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

AccountId = Annotated[
    str,
    Field(pattern=ACCOUNT_ID_PATTERN),
]


def require_account_id(value: Any, *, tool_name: str) -> str:
    """Validate the exact account id contract without trimming or coercion."""
    if not isinstance(value, str) or re.fullmatch(ACCOUNT_ID_PATTERN, value) is None:
        raise ToolError(
            "account_id must be a canonical Syncly account UUID.",
            tool_name=tool_name,
            error_type="INVALID_ARGUMENT",
        )
    return value


def require_account_id_match(
    value: Any,
    *,
    account_id: str,
    tool_name: str,
) -> None:
    """Require an owner response or cached payload to preserve ``account_id`` exactly."""
    returned_account_id = require_account_id(value, tool_name=tool_name)
    if returned_account_id != account_id:
        raise ToolError(
            f"account_id {returned_account_id} does not match requested account_id {account_id}.",
            tool_name=tool_name,
            error_type="INVALID_PAYLOAD",
        )
