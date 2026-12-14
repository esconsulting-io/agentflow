"""Resolve an approved Agent Lab draft's resource changes into the setup its lane runs with."""

from __future__ import annotations

from typing import Any

from app.api_errors import ApiError
from app.candidate_config import resolve_candidate_overrides, resolve_setup
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.database.proposed_assignments import proposed_setup_scope
from framework.error_codes import ErrorCode
from framework.models.candidate_config_overrides import CandidateConfigOverrides, RecordedSetup
from framework.services.evaluation_config_integrity import capture_configuration


async def resolve_draft(
    config: CandidateConfigOverrides,
    *,
    db: Any,
    agent_id: str,
    principal: AuthenticatedPrincipal,
    tested_user_id: str,
    runtime_defaults: dict[str, Any] | None,
) -> tuple[CandidateConfigOverrides, RecordedSetup | None]:
    """The draft's validated configuration and, when it changes the agent's rows, the setup its lane runs with.

    ``principal`` approves the draft and must be allowed every save its resource changes stand for; the setup is
    fingerprinted as ``tested_user_id``, the session owner, sees the agent, as the lane rechecks it. Changes that only
    remove tools run as the remaining tool selection. Their selections are resolved against the agent with the
    changes applied.
    """
    changes = config.resource_changes
    if changes is None:
        resolved = await resolve_candidate_overrides(
            config,
            db=db,
            agent_id=agent_id,
            tenant_id=principal.tenant_name,
            principal=principal,
            runtime_defaults=runtime_defaults,
        )
        return resolved, None
    if any(value is not None for value in (config.selected_tools, config.skills, config.artifacts)):
        raise ApiError(
            422,
            ErrorCode.AGENT_LAB_RECOMMENDATION_CONFIG_INVALID,
            "A draft states either resource_changes or the selected_tools, skills and artifacts it keeps, not both",
        )
    setup, selected_tools = await resolve_setup(
        db, agent_id, principal, "effective_config.resource_changes", changes, [], []
    )
    if setup is None:
        raise ApiError(
            422, ErrorCode.AGENT_LAB_RECOMMENDATION_CONFIG_INVALID, "effective_config.resource_changes changes nothing"
        )
    if setup.proposed is not None:
        with proposed_setup_scope(setup.proposed):
            owner_view = await capture_configuration(agent_id, tested_user_id)
        setup = setup.model_copy(update={"fingerprint": owner_view.fingerprint})
    with proposed_setup_scope(setup.proposed):
        resolved = await resolve_candidate_overrides(
            config.model_copy(update={"selected_tools": selected_tools}),
            db=db,
            agent_id=agent_id,
            tenant_id=principal.tenant_name,
            principal=principal,
            runtime_defaults=runtime_defaults,
        )
    return resolved, setup if setup.proposed is not None else None
