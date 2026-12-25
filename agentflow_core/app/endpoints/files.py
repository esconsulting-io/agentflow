"""
File management endpoints
"""

from __future__ import annotations

import json
from pathlib import PurePath

from fastapi import APIRouter, Depends, File, Form, UploadFile

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import CALLER_OWNED, authorize
from agentflow_core.app.endpoints.batch_helpers import submit_async_operation
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.batch.models import CompletionRequest, OperationItemModel, OperationJobResponse
from agentflow_core.batch.upload_parser import UploadFileFormat, parse_upload_file
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger

router = APIRouter(
    prefix="/files",
    tags=["files"],
)
logger = get_logger()

# File upload limits
MAX_FILE_SIZE = 100 * 1024 * 1024  # 100MB
MAX_ITEMS_PER_FILE = 1_000_000  # 1 million items

UPLOAD_FORMAT_BY_EXTENSION: dict[str, UploadFileFormat] = {
    ".jsonl": "jsonl",
    ".ndjson": "jsonl",
    ".json": "json",
    ".csv": "csv",
    ".tsv": "tsv",
    ".txt": "text",
    ".md": "text",
}

UPLOAD_FORMATS_DESCRIPTION = """The file's extension declares its format:

- `.jsonl` / `.ndjson`: one JSON object per line.
- `.json`: an array of JSON objects, or a single JSON object.
- `.csv` / `.tsv`: a header row of unique column names, then one item per row.
- `.txt` / `.md`: one `content` item per blank-line-separated paragraph, or per line for a single paragraph.

A file with any other extension is rejected with 415; content that does not match its declared format is rejected
with 400."""


def _upload_file_format(filename: str | None) -> UploadFileFormat:
    """Return the format declared by ``filename``'s extension, or raise 415."""
    extension = PurePath(filename).suffix.lower() if filename else ""
    file_format = UPLOAD_FORMAT_BY_EXTENSION.get(extension)
    if file_format is None:
        accepted = ", ".join(UPLOAD_FORMAT_BY_EXTENSION)
        raise ApiError(
            415,
            ErrorCode.BATCH_FILE_UNSUPPORTED,
            f"Unsupported batch file {filename!r}. The file name must end in one of: {accepted}.",
        )
    return file_format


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
    current_user: AuthenticatedPrincipal,
) -> OperationJobResponse:
    """Shared implementation for multipart batch uploads."""
    file_format = _upload_file_format(file.filename)
    content_bytes = await file.read()

    # Check file size
    if len(content_bytes) > MAX_FILE_SIZE:
        raise ApiError(
            413, ErrorCode.REQUEST_TOO_LARGE, f"File too large. Maximum size: {MAX_FILE_SIZE / 1024 / 1024:.0f}MB"
        )

    try:
        items_raw = parse_upload_file(content_bytes.decode("utf-8-sig"), file_format=file_format)
    except ValueError as exc:
        raise ApiError(400, ErrorCode.BATCH_FILE_INVALID, str(exc)) from exc
    except RecursionError as exc:  # json nesting deeper than the interpreter's recursion limit: the file is at fault
        raise ApiError(400, ErrorCode.BATCH_FILE_INVALID, f"Failed to parse file: {exc}") from exc

    if not items_raw:
        raise ApiError(400, ErrorCode.BATCH_FILE_EMPTY, "No items detected in uploaded file")

    # Check item count
    if len(items_raw) > MAX_ITEMS_PER_FILE:
        raise ApiError(413, ErrorCode.REQUEST_TOO_LARGE, f"Too many items. Maximum: {MAX_ITEMS_PER_FILE:,}")

    # Convert to item models
    items = [OperationItemModel.model_validate(item) for item in items_raw]

    response_format_dict = None
    if response_format:
        try:
            response_format_dict = json.loads(response_format)
        except json.JSONDecodeError as exc:
            raise ApiError(
                400, ErrorCode.BATCH_RESPONSE_FORMAT_INVALID, f"Invalid response_format JSON: {exc}"
            ) from exc

    fields_list = None
    if fields:
        try:
            parsed_fields = json.loads(fields)
        except json.JSONDecodeError as exc:
            raise ApiError(400, ErrorCode.BATCH_FIELDS_INVALID, f"Invalid fields JSON: {exc}") from exc
        if not isinstance(parsed_fields, list):
            raise ApiError(400, ErrorCode.BATCH_FIELDS_INVALID, "fields must be a JSON array")
        fields_list = parsed_fields

    runtime_categories_dict = None
    if runtime_categories:
        try:
            parsed_runtime_categories = json.loads(runtime_categories)
        except json.JSONDecodeError as exc:
            raise ApiError(400, ErrorCode.BATCH_CATEGORIES_INVALID, f"Invalid runtime_categories JSON: {exc}") from exc
        if not isinstance(parsed_runtime_categories, dict):
            raise ApiError(400, ErrorCode.BATCH_CATEGORIES_INVALID, "runtime_categories must be a JSON object")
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

    return await submit_async_operation(request, current_user)


@router.post(
    "",
    response_model=OperationJobResponse,
    description=UPLOAD_FORMATS_DESCRIPTION,
    dependencies=[authorize(CALLER_OWNED)],
)
async def upload_file(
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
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
        current_user=current_user,
    )
