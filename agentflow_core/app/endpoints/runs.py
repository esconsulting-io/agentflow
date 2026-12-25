"""Read, follow or cancel one retained run by its server-issued ID."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import StreamingResponse

from agentflow_core.app.endpoints.cancellation import (
    RunCancellationResponse,
    cancel_conversation_run,
    cancel_durable_client_request,
    prepare_durable_client_request,
)
from agentflow_core.app.endpoints.conversation_principal import get_conversation_principal
from agentflow_core.app.endpoints.conversation_runs import create_run_event_stream, read_accessible_run
from agentflow_core.app.endpoints.conversation_views import conversation_run_to_response
from agentflow_core.app.endpoints.execution_principal import bind_selected_scope_partition
from agentflow_core.app.schemas.conversation_stream import ConversationRunResponse
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.client_request_cancellation import (
    ClientRequestCancellationReceipt,
    PreparedClientRequestScope,
)
from agentflow_core.streaming.run_contract import RUN_SSE_MEDIA

router = APIRouter(prefix="/runs", tags=["runs"], dependencies=[Depends(bind_selected_scope_partition)])


router.add_api_route(
    "/client-request/prepare",
    prepare_durable_client_request,
    methods=["POST"],
    response_model=PreparedClientRequestScope,
)
router.add_api_route(
    "/client-request/cancel",
    cancel_durable_client_request,
    methods=["POST"],
    response_model=ClientRequestCancellationReceipt,
)


@router.get("/{run_id}")
async def get_run(
    run_id: str,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_conversation_principal)],
) -> ConversationRunResponse:
    return conversation_run_to_response(await read_accessible_run(run_id, current_user))


@router.get(
    "/{run_id}/events",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": RUN_SSE_MEDIA}}},
)
async def get_run_events(
    run_id: str,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_conversation_principal)],
    after: Annotated[str | None, Query(max_length=256)] = None,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID", max_length=256)] = None,
):
    run = await read_accessible_run(run_id, current_user)
    return await create_run_event_stream(run, current_user, after=after, last_event_id=last_event_id)


router.add_api_route(
    "/{run_id}/cancel",
    cancel_conversation_run,
    methods=["POST"],
    response_model=RunCancellationResponse,
    response_model_exclude_unset=True,
)
