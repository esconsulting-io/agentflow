"""Read-only source preparation for the existing reviewed dataset editor."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Literal

from fastapi import APIRouter, Depends, Path
from pydantic import ValidationError

from agentflow_core.agent_lab.evaluation_dataset_sources import (
    DatasetSourceChanged,
    PreparedDatasetQuestion,
    read_dataset_question_source,
)
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.domain_errors import http_domain_boundary
from agentflow_core.app.endpoints.principal_guards import require_tenant_admin_principal
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.database.connection import get_database
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from agentflow_core.database.session import DbSession

router = APIRouter(prefix="/agent-lab/sessions", tags=["Agent Lab datasets"])
conversation_router = APIRouter(prefix="/conversations", tags=["Evaluation datasets"])
_read_source = http_domain_boundary(read_dataset_question_source)


async def _prepare(
    kind: Literal["lab", "conversation"],
    conversation_id: str,
    part_id: str,
    current_user,
    *,
    session: DbSession | None = None,
):
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required to copy evaluation questions"
    )
    try:
        async with session_scope(await get_database(), session) as scoped:
            return await _read_source(
                scoped, kind=kind, conversation_id=conversation_id, part_id=part_id, user_id=current_user.user_id
            )
    except (DatasetSourceChanged, ValidationError) as exc:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_SAVED_SOURCE_UNAVAILABLE,
            "The saved source is unavailable. Reload it before copying.",
        ) from exc


@router.get("/{session_id}/messages/{message_id}/dataset-question", response_model=PreparedDatasetQuestion)
async def prepare_lab_dataset_question(
    session_id: Annotated[str, Path(min_length=1, max_length=255)],
    message_id: Annotated[str, Path(min_length=1, max_length=255)],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
) -> PreparedDatasetQuestion:
    return await _prepare("lab", session_id, message_id, current_user)


@conversation_router.get("/{conversation_id}/parts/{part_id}/dataset-question", response_model=PreparedDatasetQuestion)
async def prepare_conversation_dataset_question(
    conversation_id: Annotated[str, Path(min_length=1, max_length=255)],
    part_id: Annotated[str, Path(min_length=1, max_length=255)],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
) -> PreparedDatasetQuestion:
    return await _prepare("conversation", conversation_id, part_id, current_user)
