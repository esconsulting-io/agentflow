"""
File management endpoints
"""

from __future__ import annotations

import json

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile

from app.endpoints.completions import submit_async_operation
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.batch.models import CompletionRequest, OperationItemModel, OperationJobResponse
from framework.logging.enhanced_logger import get_logger
from framework.utils.file_parsers import parse_upload_file

router = APIRouter(
    prefix="/files",
    tags=["files"],
)
logger = get_logger()

# File upload limits
MAX_FILE_SIZE = 100 * 1024 * 1024  # 100MB
MAX_ITEMS_PER_FILE = 1_000_000  # 1 million items


async def submit_uploaded_batch_file(
    *,
    file: UploadFile,
    operation: str | None,
    categories: str | None,
    multi_label: bool,
    summary_instructions: str | None,
    extraction_instructions: str | None,
    fields: str | None,
    runtime_categories: str | None,
    include_context: bool | None,
    system_prompt: str | None,
    user_prompt_template: str | None,
    template: str | None,
    response_format: str | None,
    model: str | None,
    temperature: float | None,
    max_tokens: int | None,
    max_concurrent: int | None,
    webhook_url: str | None,
    webhook_secret: str | None,
    background_tasks: BackgroundTasks,
    current_user: Auth0User,
) -> OperationJobResponse:
    """Shared implementation for multipart batch uploads."""
    content_bytes = await file.read()

    # Check file size
    if len(content_bytes) > MAX_FILE_SIZE:
        raise HTTPException(
            status_code=413, detail=f"File too large. Maximum size: {MAX_FILE_SIZE / 1024 / 1024:.0f}MB"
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
        raise HTTPException(status_code=413, detail=f"Too many items. Maximum: {MAX_ITEMS_PER_FILE:,}")

    # Convert to item models
    items = [OperationItemModel.model_validate(item) for item in items_raw]

    response_format_dict = None
    if response_format:
        try:
            response_format_dict = json.loads(response_format)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid response_format JSON: {exc}") from exc

    fields_list = None
    if fields:
        try:
            parsed_fields = json.loads(fields)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid fields JSON: {exc}") from exc
        if not isinstance(parsed_fields, list):
            raise HTTPException(status_code=400, detail="fields must be a JSON array")
        fields_list = parsed_fields

    runtime_categories_dict = None
    if runtime_categories:
        try:
            parsed_runtime_categories = json.loads(runtime_categories)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid runtime_categories JSON: {exc}") from exc
        if not isinstance(parsed_runtime_categories, dict):
            raise HTTPException(status_code=400, detail="runtime_categories must be a JSON object")
        runtime_categories_dict = parsed_runtime_categories

    category_list = None
    if categories:
        category_list = [category.strip() for category in categories.split(",") if category.strip()]

    request = CompletionRequest(
        items=items,
        operation="label" if operation == "classify" else operation,
        system_prompt=system_prompt,
        user_prompt_template=user_prompt_template,
        template=template,
        response_format=response_format_dict,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        max_concurrent=max_concurrent,
        categories=category_list,
        multi_label=multi_label,
        summary_instructions=summary_instructions,
        extraction_instructions=extraction_instructions,
        fields=fields_list,
        runtime_categories=runtime_categories_dict,
        include_context=include_context,
        webhook_url=webhook_url,
        webhook_secret=webhook_secret,
    )

    return await submit_async_operation(request, background_tasks, current_user)


@router.post("", response_model=OperationJobResponse)
async def upload_file(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    operation: str | None = Form(default=None),
    categories: str | None = Form(default=None),
    multi_label: bool = Form(default=False),
    summary_instructions: str | None = Form(default=None),
    extraction_instructions: str | None = Form(default=None),
    fields: str | None = Form(default=None),
    runtime_categories: str | None = Form(default=None),
    include_context: bool | None = Form(default=None),
    system_prompt: str | None = Form(default=None),
    user_prompt_template: str | None = Form(default=None),
    template: str | None = Form(default=None),
    response_format: str | None = Form(default=None),
    model: str | None = Form(default=None),
    temperature: float | None = Form(default=None),
    max_tokens: int | None = Form(default=None),
    max_concurrent: int | None = Form(default=None),
    webhook_url: str | None = Form(default=None),
    webhook_secret: str | None = Form(default=None),
    current_user: Auth0User = Depends(get_current_user),
) -> OperationJobResponse:
    """Upload a file for batch processing."""
    return await submit_uploaded_batch_file(
        file=file,
        operation=operation,
        categories=categories,
        multi_label=multi_label,
        summary_instructions=summary_instructions,
        extraction_instructions=extraction_instructions,
        fields=fields,
        runtime_categories=runtime_categories,
        include_context=include_context,
        system_prompt=system_prompt,
        user_prompt_template=user_prompt_template,
        template=template,
        response_format=response_format,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        max_concurrent=max_concurrent,
        webhook_url=webhook_url,
        webhook_secret=webhook_secret,
        background_tasks=background_tasks,
        current_user=current_user,
    )
