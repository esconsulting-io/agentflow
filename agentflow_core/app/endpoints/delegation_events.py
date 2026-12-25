"""Authenticated transport for an existing native delegation event binding."""

from typing import Annotated

from fastapi import APIRouter, Depends, Security
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from agentflow_core.agents.delegation_events import (
    cancel_delegation_event_target,
    deliver_delegation_event,
    inspect_delegation_event_target,
)
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import authorize, user_or_machine_scope
from agentflow_core.app.endpoints.cancellation import tenant_admin_cancellation_authority
from agentflow_core.app.endpoints.execution_principal import bind_selected_scope_partition
from agentflow_core.app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE, MACHINE_CANCELLATIONS_SCOPE
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.cancellation import OperationCancelled
from agentflow_core.database.errors import DatabaseError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.delegation_event_contract import (
    DelegatedExecutionTarget,
    DelegationCancellationReceipt,
    DelegationEventConflict,
    DelegationEventReceipt,
    DelegationEventState,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.plugins.contracts import PluginProviderUnavailableError
from agentflow_core.plugins.registry import PluginProviderNotFoundError
from agentflow_core.utils.validation import is_unpadded_str

router = APIRouter(
    prefix="/delegation-events",
    tags=["delegation-events"],
    dependencies=[Depends(bind_selected_scope_partition)],
)


# Native event delivery: a user, or a machine token with agentflow:agent:chat (SEC-2).
EventPrincipal = authorize(
    user_or_machine_scope(MACHINE_AGENT_CHAT_SCOPE),
    detail="Machine principals require agentflow:agent:chat for native event delivery.",
    principal=Security(get_current_principal, scopes=[MACHINE_AGENT_CHAT_SCOPE]),
)
# Same authentication and rule as cancellation.get_cancellation_principal, declared as a registry policy.
CancellationPrincipal = authorize(
    user_or_machine_scope(MACHINE_CANCELLATIONS_SCOPE),
    detail="Machine principals require the 'agentflow:cancellations' scope for cancellation APIs.",
    principal=Security(get_current_principal, scopes=[MACHINE_CANCELLATIONS_SCOPE]),
)


class DelegationEventDeliveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    target: DelegatedExecutionTarget
    delivery_id: Annotated[str, Field(min_length=1, max_length=255)]
    event: dict[str, JsonValue]

    @field_validator("delivery_id")
    @classmethod
    def exact_delivery_id(cls, value: str) -> str:
        if not is_unpadded_str(value):
            raise ValueError("delivery_id must be an exact identifier")
        return value


@router.post("/inspect", response_model=DelegationEventState)
async def inspect_event_binding(
    target: DelegatedExecutionTarget,
    _principal: Annotated[AuthenticatedPrincipal, EventPrincipal],
) -> DelegationEventState:
    """Check a saved target without arming, waiting, dispatching or resuming."""
    try:
        return await inspect_delegation_event_target(target)
    except PermissionError as exc:
        raise ApiError(404, ErrorCode.DELEGATION_BINDING_NOT_FOUND, "Delegation event binding was not found.") from exc
    except (DelegationEventConflict, OperationCancelled) as exc:
        raise ApiError(
            409, ErrorCode.DELEGATION_BINDING_CONFLICT, "Delegation event binding is no longer available."
        ) from exc
    except (
        DatabaseError,
        ConnectionError,
        TimeoutError,
        ValueError,
        PluginProviderUnavailableError,
        PluginProviderNotFoundError,
    ) as exc:
        raise ApiError(503, ErrorCode.DELEGATION_STATE_UNAVAILABLE, "Delegation event state is unavailable.") from exc


@router.post("/deliver", response_model=DelegationEventReceipt)
async def deliver_event(
    request: DelegationEventDeliveryRequest,
    _principal: Annotated[AuthenticatedPrincipal, EventPrincipal],
) -> DelegationEventReceipt:
    """Accept one immutable delivery; acceptance does not mean task completion."""
    try:
        return await deliver_delegation_event(
            target=request.target, delivery_id=request.delivery_id, event=request.event
        )
    except PermissionError as exc:
        raise ApiError(404, ErrorCode.DELEGATION_BINDING_NOT_FOUND, "Delegation event binding was not found.") from exc
    except DelegationEventConflict as exc:
        raise ApiError(409, ErrorCode.DELEGATION_BINDING_CONFLICT, str(exc)) from exc
    except OperationCancelled as exc:
        raise ApiError(409, ErrorCode.EXECUTION_STOPPING, "Cancellation was requested for this execution.") from exc
    except (
        DatabaseError,
        ConnectionError,
        TimeoutError,
        ValueError,
        PluginProviderUnavailableError,
        PluginProviderNotFoundError,
    ) as exc:
        raise ApiError(
            503, ErrorCode.DELEGATION_DELIVERY_UNAVAILABLE, "Delegation event delivery is unavailable."
        ) from exc


@router.post("/cancel", response_model=DelegationCancellationReceipt)
async def cancel_event_binding(
    target: DelegatedExecutionTarget,
    principal: Annotated[AuthenticatedPrincipal, CancellationPrincipal],
) -> DelegationCancellationReceipt:
    """Stop the actual owned invocation, including retained completed/failed targets."""
    authority = await tenant_admin_cancellation_authority(principal)
    try:
        return await cancel_delegation_event_target(target, authority=authority)
    except PermissionError as exc:
        raise ApiError(404, ErrorCode.DELEGATION_BINDING_NOT_FOUND, "Delegation event binding was not found.") from exc
    except DelegationEventConflict as exc:
        raise ApiError(409, ErrorCode.DELEGATION_BINDING_CONFLICT, str(exc)) from exc
    except (DatabaseError, ConnectionError, TimeoutError, ValueError) as exc:
        raise ApiError(
            503, ErrorCode.DELEGATION_CANCEL_UNAVAILABLE, "Delegation event cancellation is unavailable."
        ) from exc
