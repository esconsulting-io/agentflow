"""
File management endpoints
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile

from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.batch.models import OperationJobResponse
from framework.utils.file_parsers import parse_upload_file

from .completions import (
    CompletionRequest,
    OperationItemModel,
    submit_async_operation,
)

router = APIRouter(
    prefix="/api/files",
    tags=["files"],
    dependencies=[Depends(get_current_user)],
)
logger = get_logger()

# File upload limits
MAX_FILE_SIZE = 100 * 1024 * 1024  # 100MB
MAX_ITEMS_PER_FILE = 1_000_000  # 1 million items


@router.post("", response_model=OperationJobResponse)
async def upload_file(
    file: UploadFile = File(...),
    operation: str | None = Form(default=None),
    system_prompt: str | None = Form(default=None),
    user_prompt_template: str | None = Form(default=None),
    template: str | None = Form(default=None),
    response_format: str | None = Form(default=None),
    model: str | None = Form(default=None),
    temperature: float | None = Form(default=None),
    max_tokens: int | None = Form(default=None),
    background_tasks: BackgroundTasks = BackgroundTasks(),
    current_user: Auth0User = Depends(get_current_user),
) -> OperationJobResponse:
    """Upload a file for batch processing."""
    content_bytes = await file.read()
    
    # Check file size
    if len(content_bytes) > MAX_FILE_SIZE:
        raise HTTPException(
            status_code=413,
            detail=f"File too large. Maximum size: {MAX_FILE_SIZE / 1024 / 1024:.0f}MB"
        )
    
    try:
        items_raw = parse_upload_file(content_bytes.decode("utf-8"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed to parse file: {exc}") from exc

    if not items_raw:
        raise HTTPException(status_code=400, detail="No items detected in uploaded file")
    
    # Check item count
    if len(items_raw) > MAX_ITEMS_PER_FILE:
        raise HTTPException(
            status_code=413,
            detail=f"Too many items. Maximum: {MAX_ITEMS_PER_FILE:,}"
        )

    # Convert to item models
    items = [OperationItemModel.model_validate(item) for item in items_raw]

    response_format_dict = None
    if response_format:
        try:
            response_format_dict = json.loads(response_format)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid response_format JSON: {exc}") from exc

    request = CompletionRequest(
        items=items,
        operation=operation,
        system_prompt=system_prompt,
        user_prompt_template=user_prompt_template,
        template=template,
        response_format=response_format_dict,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
    )

    return await submit_async_operation(request, background_tasks, current_user)

