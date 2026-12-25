"""Owner pre-authorization of approval-gated tools for one automation (A13).

An automation's owner may approve, once, on an approval card at save/update time, that specific approval-gated tools
run in that automation's unattended runs without pausing. The workflow engine stores each grant with who granted it,
when, and the tool's approval-contract fingerprint at that time, and sends the grants with every run.

A grant is effective in a run only when all of these hold:
- the run is a trusted workflow run signed on behalf of a user (delegated actor), and that user granted it, so a grant
  never applies to anyone else and stops applying when the automation's owner changes;
- the tool's declared approval is still overridable: non-overridable tools (``policy_overridable=False``) always pause;
- the tool's approval contract still has the fingerprint recorded with the grant: changing the tool's approval
  config clears every grant for it.

A run approval policy of ``never`` without an effective grant cannot waive a tool's own approval in an unattended run.
"""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
from typing import TypedDict

from pydantic import BaseModel, ConfigDict, field_validator

from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.validation import is_exact_str

logger = get_logger()


class ToolPreAuthorization(BaseModel):
    """One owner grant, as the workflow engine sends it with a run."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    tool_name: str
    authorized_by_user_id: str
    authorized_at: str
    approval_fingerprint: str

    @field_validator("tool_name", "authorized_by_user_id", "approval_fingerprint")
    @classmethod
    def _exact(cls, value: str) -> str:
        if not is_exact_str(value):
            raise ValueError("must be a non-empty unpadded string")
        return value

    @field_validator("authorized_at")
    @classmethod
    def _timestamp(cls, value: str) -> str:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("authorized_at must include a timezone")
        return value


class ApprovalContract(TypedDict):
    """What an owner can pre-authorize for one tool."""

    tool_name: str
    approval_required: bool
    pre_authorizable: bool
    approval_fingerprint: str | None


def approval_fingerprint(tool_name: str, approval_config: ApprovalConfig) -> str:
    """A stable fingerprint of a tool's declared approval contract."""
    document = {"tool": tool_name, "approval": approval_config.model_dump(mode="json")}
    return hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()[:32]


def approval_contract(tool_name: str, approval_config: ApprovalConfig | None) -> ApprovalContract:
    """What an owner can pre-authorize for one tool."""
    required = approval_config is not None and approval_config.enabled
    fingerprint = approval_fingerprint(tool_name, approval_config) if required and approval_config else None
    return {
        "tool_name": tool_name,
        "approval_required": required,
        "pre_authorizable": bool(required and approval_config is not None and approval_config.policy_overridable),
        "approval_fingerprint": fingerprint,
    }


def effective_pre_authorized_tools(
    grants: list[ToolPreAuthorization],
    *,
    principal: AuthenticatedPrincipal,
    declared_approvals: dict[str, ApprovalConfig | None],
) -> list[str]:
    """The tool names whose grants hold for this run; every other grant is logged and has no effect."""
    actor = principal.delegated_actor
    effective: list[str] = []
    for grant in grants:
        declared = declared_approvals.get(grant.tool_name)
        reason: str | None = None
        if actor is None:
            reason = "run is not signed on behalf of a user"
        elif grant.authorized_by_user_id != actor.identity.subject:
            reason = "granted by someone other than the run's owner"
        elif declared is None or not declared.enabled:
            reason = "tool has no approval to pre-authorize"
        elif not declared.policy_overridable:
            reason = "tool's approval cannot be pre-authorized"
        elif grant.approval_fingerprint != approval_fingerprint(grant.tool_name, declared):
            reason = "tool's approval config changed since the grant"
        if reason is None:
            effective.append(grant.tool_name)
            continue
        logger.warning(
            f"Tool pre-authorization for '{grant.tool_name}' has no effect: {reason}",
            event="tool_pre_authorization_ineffective",
            data={"tool_name": grant.tool_name, "reason": reason},
        )
    return sorted(set(effective))


__all__ = [
    "ToolPreAuthorization",
    "approval_contract",
    "approval_fingerprint",
    "effective_pre_authorized_tools",
]
