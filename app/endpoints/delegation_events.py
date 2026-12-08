"""Authenticated transport for an existing native delegation event binding."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Security
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from app.endpoints.cancellation import get_cancellation_principal, tenant_admin_cancellation_authority
from app.endpoints.execution_principal import bind_selected_scope_partition
from app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE, require_user_or_scoped_machine_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.cancellation import OperationCancelled
from framework.database.errors import DatabaseError
from framework.extensions.delegation_events import (
    DelegatedExecutionTarget,
    DelegationCancellationReceipt,
    DelegationEventConflict,
    DelegationEventReceipt,
    DelegationEventState,
)
from framework.plugins.contracts import PluginProviderUnavailableError
from framework.plugins.registry import PluginProviderNotFoundError
from framework.services.delegation_events import (
    cancel_delegation_event_target,
    deliver_delegation_event,
    inspect_delegation_event_target,
)

router = APIRouter(
    prefix="/delegation-events",
    tags=["delegation-events"],
    dependencies=[Depends(bind_selected_scope_partition)],
)


async def get_event_principal(
    current_principal: Annotated[
        AuthenticatedPrincipal, Security(get_current_principal, scopes=[MACHINE_AGENT_CHAT_SCOPE])
    ],
) -> AuthenticatedPrincipal:
    require_user_or_scoped_machine_principal(
        current_principal,
        required_scope=MACHINE_AGENT_CHAT_SCOPE,
        detail="Machine principals require agentflow:agent:chat for native event delivery.",
    )
    return current_principal


class DelegationEventDeliveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    target: DelegatedExecutionTarget
    delivery_id: Annotated[str, Field(min_length=1, max_length=255)]
    event: dict[str, JsonValue]

    @field_validator("delivery_id")
    @classmethod
    def exact_delivery_id(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("delivery_id must be an exact identifier")
        return value


@router.post("/inspect", response_model=DelegationEventState)
async def inspect_event_binding(
    target: DelegatedExecutionTarget,
    _principal: Annotated[AuthenticatedPrincipal, Depends(get_event_principal)],
) -> DelegationEventState:
    """Check a saved target without arming, waiting, dispatching or resuming."""
    try:
        return await inspect_delegation_event_target(target)
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="Delegation event binding was not found.") from exc
    except (DelegationEventConflict, OperationCancelled) as exc:
        raise HTTPException(status_code=409, detail="Delegation event binding is no longer available.") from exc
    except (
        DatabaseError,
        ConnectionError,
        TimeoutError,
        ValueError,
        PluginProviderUnavailableError,
        PluginProviderNotFoundError,
    ) as exc:
        raise HTTPException(status_code=503, detail="Delegation event state is unavailable.") from exc


@router.post("/deliver", response_model=DelegationEventReceipt)
async def deliver_event(
    request: DelegationEventDeliveryRequest,
    _principal: Annotated[AuthenticatedPrincipal, Depends(get_event_principal)],
) -> DelegationEventReceipt:
    """Accept one immutable delivery; acceptance does not mean task completion."""
    try:
        return await deliver_delegation_event(
            target=request.target, delivery_id=request.delivery_id, event=request.event
        )
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="Delegation event binding was not found.") from exc
    except DelegationEventConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OperationCancelled as exc:
        raise HTTPException(status_code=409, detail="Cancellation was requested for this execution.") from exc
    except (
        DatabaseError,
        ConnectionError,
        TimeoutError,
        ValueError,
        PluginProviderUnavailableError,
        PluginProviderNotFoundError,
    ) as exc:
        raise HTTPException(status_code=503, detail="Delegation event delivery is unavailable.") from exc


@router.post("/cancel", response_model=DelegationCancellationReceipt)
async def cancel_event_binding(
    target: DelegatedExecutionTarget,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_cancellation_principal)],
) -> DelegationCancellationReceipt:
    """Stop the actual owned invocation, including retained completed/failed targets."""
    authority = await tenant_admin_cancellation_authority(principal)
    try:
        return await cancel_delegation_event_target(target, authority=authority)
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="Delegation event binding was not found.") from exc
    except DelegationEventConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (DatabaseError, ConnectionError, TimeoutError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="Delegation event cancellation is unavailable.") from exc
