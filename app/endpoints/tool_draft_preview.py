"""Explicit sample execution of a reviewed tool draft with network and credentials denied."""

import asyncio
import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictInt, ValidationError, field_validator

from app.api_errors import ApiError, api_error_responses
from app.authorization import authorize, resource_writer
from app.endpoints import tools
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.error_codes import ErrorCode
from framework.exceptions import ToolValidationError
from framework.services.catalog_draft_service import CatalogDraftError, require_catalog_draft
from framework.services.tool_draft_preview_service import execute_preview, latest_preview
from framework.services.tool_service import ToolData, tool_runtime_from_data
from framework.tools.draft import ToolDraftContent
from framework.tools.draft_preview import ToolDraftPreviewReceipt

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


@router.get(
    "/tools/drafts/{draft_id}/preview",
    response_model=ToolDraftPreviewReceipt | None,
    responses=api_error_responses(403, 409),
)
async def get_tool_draft_preview(draft_id: str, current_user: CurrentUser) -> ToolDraftPreviewReceipt | None:
    await tools._require_tool_write(current_user)
    try:
        return await latest_preview(draft_id, current_user.user_id)
    except CatalogDraftError as exc:
        raise ApiError(409, ErrorCode.TOOL_DRAFT_PREVIEW_CONFLICT, str(exc)) from exc


@router.post(
    "/tools/drafts/{draft_id}/preview",
    response_model=ToolDraftPreviewReceipt,
    responses=api_error_responses(403, 409, 422, 503),
    dependencies=[
        authorize(
            resource_writer("tools:write", "tools:admin", "tools:*"),
            detail=tools._TOOL_ADMIN_MESSAGE,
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
        review = tools._permission_review(definition, resolved)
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
    except CatalogDraftError as exc:
        raise ApiError(409, ErrorCode.TOOL_DRAFT_PREVIEW_CONFLICT, str(exc)) from exc
