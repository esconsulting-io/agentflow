"""Explicit sample execution of a reviewed tool draft with network and credentials denied.

Any signed-in user previews only their own drafts (``require_catalog_draft`` is scoped to the caller). A preview
runs with no host capabilities, at most 10 seconds, one at a time per draft: less than the same code could do as the
caller's own private tool.
"""

import asyncio
import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictInt, ValidationError, field_validator

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import authorize, resource_author
from agentflow_core.app.endpoints import tools
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.catalog_authoring.catalog_draft_service import require_catalog_draft
from agentflow_core.conversations.access_control_service import ConversationAccessDenied
from agentflow_core.domain_errors import CatalogDraftError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.exceptions import ToolValidationError
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.tool_data import ToolData
from agentflow_core.tools.draft import ToolDraftContent
from agentflow_core.tools.draft_preview import ToolDraftPreviewReceipt
from agentflow_core.tools.tool_draft_preview_service import execute_preview, latest_preview
from agentflow_core.tools.tool_service import tool_runtime_from_data

router = APIRouter(tags=["tools"])
CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_principal)]


class ToolDraftPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    permission_review_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    arguments: dict[str, JsonValue]
    timeout_seconds: StrictInt = Field(default=5, ge=1, le=10)

    @field_validator("arguments")
    @classmethod
    def bounded_arguments(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        if len(json.dumps(value, allow_nan=False).encode()) > 16_384:
            raise ValueError("Sample arguments exceed 16 KiB")
        return value


def _draft_not_found() -> ApiError:
    """Another user's draft does not exist for the caller, like a missing one."""
    return ApiError(409, ErrorCode.TOOL_DRAFT_PREVIEW_CONFLICT, "The catalog draft does not exist.")


@router.get(
    "/tools/drafts/{draft_id}/preview",
    response_model=ToolDraftPreviewReceipt | None,
    responses=api_error_responses(403, 409),
)
async def get_tool_draft_preview(draft_id: str, current_user: CurrentUser) -> ToolDraftPreviewReceipt | None:
    await tools._require_tool_reader(current_user, include_unavailable=False)
    try:
        return await latest_preview(draft_id, current_user.user_id)
    except ConversationAccessDenied as exc:
        raise _draft_not_found() from exc
    except CatalogDraftError as exc:
        raise ApiError(409, ErrorCode.TOOL_DRAFT_PREVIEW_CONFLICT, str(exc)) from exc


@router.post(
    "/tools/drafts/{draft_id}/preview",
    response_model=ToolDraftPreviewReceipt,
    responses=api_error_responses(403, 409, 422, 503),
    dependencies=[
        authorize(
            resource_author("tools:write", "tools:admin", "tools:*"),
            detail=tools._TOOL_AUTHOR_MESSAGE,
            principal=Depends(get_current_principal),
        )
    ],
)
async def preview_tool_draft(
    draft_id: str,
    request: ToolDraftPreviewRequest,
    current_user: CurrentUser,
) -> ToolDraftPreviewReceipt:
    try:
        saved = await require_catalog_draft(draft_id, "tool", current_user.user_id)
        draft = ToolDraftContent.model_validate(saved.content)
        definition = tools.ToolCreateRequest.model_validate(draft.model_dump(mode="json"))
        resolved = await asyncio.to_thread(
            tools.resolve_sandbox_runtime, **tools._sandbox_runtime_arguments(definition)
        )
        review = tools._permission_review(definition, resolved, current_user)
        if review.fingerprint != request.permission_review_fingerprint:
            raise ApiError(
                409, ErrorCode.TOOL_PERMISSION_REVIEW_REQUIRED, "The draft changed. Review its permissions again."
            )
        runtime = tool_runtime_from_data(
            ToolData(
                id=f"preview_{draft_id}",
                name=draft.name,
                description=draft.description,
                function_code=draft.function_code,
                configuration=dict(resolved),
                is_public=False,
            )
        )
        try:
            arguments = runtime.validate_parameters(request.arguments)
        except ToolValidationError as exc:
            raise ApiError(
                422,
                ErrorCode.TOOL_DRAFT_PREVIEW_ARGUMENTS_INVALID,
                "Sample arguments do not match the declared parameters.",
            ) from exc
        return await execute_preview(
            draft_id=draft_id,
            principal=current_user,
            request_id=request.request_id,
            permission_review_fingerprint=review.fingerprint,
            arguments=arguments,
            timeout_seconds=request.timeout_seconds,
            content=saved.content,
            export_name=resolved["export_name"],
            param_names=resolved["param_names"],
        )
    except ValidationError as exc:
        raise ApiError(
            422, ErrorCode.TOOL_DRAFT_PREVIEW_INVALID, "Check the saved draft definition before previewing it."
        ) from exc
    except PermissionError as exc:
        raise ApiError(403, ErrorCode.TOOL_DRAFT_PREVIEW_FORBIDDEN, str(exc)) from exc
    except ConversationAccessDenied as exc:
        raise _draft_not_found() from exc
    except CatalogDraftError as exc:
        raise ApiError(409, ErrorCode.TOOL_DRAFT_PREVIEW_CONFLICT, str(exc)) from exc
