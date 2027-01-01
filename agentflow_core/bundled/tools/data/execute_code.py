"""Execute Python or JavaScript in single-use SugarBun workers and save results for chat."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import time
from typing import Annotated, Any, Literal

from pydantic import Field

from agentflow_core import ToolRuntimeContext
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.markers import ARTIFACT_ID_PATTERN
from agentflow_core.bundled.artifacts.code_execution_result.content import (
    CodeDatasetInput,
    CodeExecutionResult,
    CodeLanguage,
)
from agentflow_core.config.database_pool import parse_env_int
from agentflow_core.database import connection
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.dataset_store import DatasetUnavailableError, ResolvedDataset, resolve_dataset
from agentflow_core.decorators import tool
from agentflow_core.exceptions import ToolError
from agentflow_core.security.redaction import redact_text
from agentflow_core.tools.sandbox.worker_pool import SandboxWorkerTimeoutError, get_sandbox_worker_pool
from agentflow_core.utils.text_edits import replace_exact_text

EXECUTE_CODE_TOOL_NAME = "execute_code"
PYTHON_STATS_TOOL_NAME = "python_stats"
CODE_RESULT_ARTIFACT_TYPE = "code_execution_result"
MAX_CODE_CHARS = 200_000
MAX_STDOUT_CHARS = 100_000
MAX_TABLE_ROWS = 500_000
MAX_TABLE_BYTES = 16 * 1024 * 1024
EXECUTION_TIMEOUT_SECONDS = 60.0
WORKER_STARTUP_TIMEOUT_SECONDS = float(parse_env_int("SANDBOX_PYTHON_STARTUP_TIMEOUT_SECONDS", 60, minimum=1))

CacheId = Annotated[str, Field(pattern=r"^cr_[a-f0-9]{12}$")]
AnalysisCode = Annotated[str, Field(min_length=1, max_length=MAX_CODE_CHARS)]
StatsColumns = Annotated[list[str], Field(min_length=1)]


@dataclass(frozen=True, slots=True)
class _TableInput:
    cache_id: str
    data: str | list[dict[str, Any]]
    rows: int
    truncated: bool


async def _resolve_table(runtime: ToolRuntimeContext, cache_id: str) -> ResolvedDataset:
    conversation_id = runtime.conversation.conversation_id
    if not conversation_id:
        raise ToolError(
            "execute_code needs a conversation to read a cached dataset",
            tool_name=EXECUTE_CODE_TOOL_NAME,
            error_type="CodeExecutionNoConversation",
        )
    try:
        resolved = await resolve_dataset(conversation_id, cache_id)
    except DatasetUnavailableError as exc:
        raise ToolError(
            str(exc), tool_name=EXECUTE_CODE_TOOL_NAME, error_type="CodeExecutionDatasetUnavailable"
        ) from exc
    if resolved is None:
        raise ToolError(
            f"{cache_id} is not a cached dataset issued in this conversation",
            tool_name=EXECUTE_CODE_TOOL_NAME,
            error_type="CodeExecutionDatasetNotFound",
        )
    return resolved


def _export_table(resolved: ResolvedDataset, language: CodeLanguage = "python") -> _TableInput:
    """Encode a cached dataset for the selected runtime, rejecting datasets over the row or byte limit."""
    rows = len(resolved.dataset.rows)
    if rows > MAX_TABLE_ROWS:
        raise ToolError(
            f"Dataset {resolved.cache_id} has {rows:,} rows; execute_code accepts at most {MAX_TABLE_ROWS:,}. "
            "Aggregate or filter it first.",
            tool_name=EXECUTE_CODE_TOOL_NAME,
            error_type="CodeExecutionInputTooLarge",
        )
    data: str | list[dict[str, Any]]
    if language == "javascript":
        data = resolved.dataset.rows
        input_bytes = len(json.dumps(data, ensure_ascii=False, allow_nan=False).encode())
    else:
        import pandas as pd  # noqa: PLC0415  # LAYER-1[optional-sdk]: pandas loads only when a dataset is handed to the sandbox

        frame = pd.DataFrame(resolved.dataset.rows, columns=resolved.dataset.column_names)
        csv_text = frame.to_csv(index=False)
        input_bytes = len(csv_text.encode("utf-8"))
        data = csv_text
    if input_bytes > MAX_TABLE_BYTES:
        format_name = "CSV" if language == "python" else "JSON"
        raise ToolError(
            f"Dataset {resolved.cache_id} is {input_bytes:,} bytes as {format_name}; execute_code accepts at most "
            f"{MAX_TABLE_BYTES:,}. Select fewer columns or rows first.",
            tool_name=EXECUTE_CODE_TOOL_NAME,
            error_type="CodeExecutionInputTooLarge",
        )
    return _TableInput(cache_id=resolved.cache_id, data=data, rows=rows, truncated=resolved.truncated)


@dataclass(frozen=True, slots=True)
class _SandboxRun:
    status: Literal["success", "error"]
    result: Any
    error: str | None
    stdout: str
    stdout_truncated: bool
    execution_time: float


def _run_in_sandbox(
    *, tenant_id: str, code: str, table: _TableInput | None, language: CodeLanguage = "python"
) -> _SandboxRun:
    params = {
        "code": code,
        ("table_csv" if language == "python" else "rows"): table.data if table is not None else None,
        "max_output_chars": MAX_STDOUT_CHARS,
    }
    start = time.monotonic()
    try:
        pool = get_sandbox_worker_pool()
        if language == "javascript":
            outcome = pool.run_javascript(tenant_id=tenant_id, params=params, timeout=EXECUTION_TIMEOUT_SECONDS)
        else:
            outcome = pool.run_python(
                tenant_id=tenant_id,
                params=params,
                timeout=EXECUTION_TIMEOUT_SECONDS,
                startup_timeout=WORKER_STARTUP_TIMEOUT_SECONDS,
            )
    except SandboxWorkerTimeoutError as exc:
        raise ToolError(
            f"Code execution stopped: {exc}. The sandbox worker was terminated.",
            tool_name=EXECUTE_CODE_TOOL_NAME,
            error_type="CodeExecutionTimeout",
        ) from exc
    elapsed = time.monotonic() - start
    if not isinstance(outcome, dict) or outcome.get("status") not in {"success", "error"}:
        raise RuntimeError(f"Code sandbox returned an unexpected payload: {redact_text(repr(outcome), max_chars=500)}")
    failed = outcome["status"] == "error"
    return _SandboxRun(
        status=outcome["status"],
        result=None if failed else outcome["result"],
        error=outcome["error"] if failed else None,
        stdout=outcome["stdout"],
        stdout_truncated=outcome["stdout_truncated"],
        execution_time=elapsed,
    )


def _stdout_fields(run: _SandboxRun) -> dict[str, Any]:
    fields: dict[str, Any] = {"stdout": run.stdout} if run.stdout else {}
    if run.stdout_truncated:
        fields["stdout_truncated"] = True
        fields["stdout_char_limit"] = MAX_STDOUT_CHARS
    return fields


def _execution_error(run: _SandboxRun, details: dict[str, Any]) -> ToolError:
    return ToolError(
        redact_text(f"Code execution failed:\n{run.error}", max_chars=4000),
        tool_name=EXECUTE_CODE_TOOL_NAME,
        error_type="CodeExecutionError",
        details={"execution_time": run.execution_time, **_stdout_fields(run), **details},
    )


def _success_payload(run: _SandboxRun, table: _TableInput | None) -> dict[str, Any]:
    payload: dict[str, Any] = {"status": "success", "result": run.result, "execution_time": run.execution_time}
    if table is not None:
        payload["dataset"] = table.cache_id
        payload["dataset_rows"] = table.rows
        payload["dataset_truncated"] = table.truncated
    payload.update(_stdout_fields(run))
    return payload


@dataclass(frozen=True, slots=True)
class _ResultOwner:
    conversation_id: str
    message_id: str


def _require_result_owner(runtime: ToolRuntimeContext) -> _ResultOwner:
    conversation_id = runtime.conversation.conversation_id
    message_id = runtime.conversation.message_id
    if not conversation_id or not message_id:
        raise ToolError(
            "execute_code needs a conversation message to record its result",
            tool_name=EXECUTE_CODE_TOOL_NAME,
            error_type="CodeExecutionNoConversation",
        )
    return _ResultOwner(conversation_id=conversation_id, message_id=message_id)


async def _record_run(
    owner: _ResultOwner, *, language: CodeLanguage, code: str, run: _SandboxRun, table: _TableInput | None
) -> str:
    """Persist the run as a code_execution_result artifact and return its id."""
    content = CodeExecutionResult(
        language=language,
        status=run.status,
        code=code,
        result=run.result,
        error=run.error,
        stdout=run.stdout,
        stdout_truncated=run.stdout_truncated,
        stdout_char_limit=MAX_STDOUT_CHARS,
        execution_time=run.execution_time,
        dataset=(
            None
            if table is None
            else CodeDatasetInput(cache_id=table.cache_id, rows=table.rows, truncated=table.truncated)
        ),
    ).model_dump()
    artifact = await ArtifactService.create_artifact(
        conversation_id=owner.conversation_id,
        artifact_type=CODE_RESULT_ARTIFACT_TYPE,
        content=content,
        created_by_part_id=owner.message_id,
    )
    return artifact.id


def _require_tenant_id(runtime: ToolRuntimeContext) -> str:
    tenant_id = runtime.identity.tenant_id
    if not tenant_id:
        raise ToolError(
            "execute_code requires a tenant context",
            tool_name=EXECUTE_CODE_TOOL_NAME,
            error_type="CodeExecutionNoTenant",
        )
    return tenant_id


async def _edit_source(
    owner: _ResultOwner, code_result_id: str, old_text: str, code: str, replace_all: bool
) -> tuple[str, str | None]:
    store = ArtifactReadStore(await connection.get_database())
    rows = await store.get_artifacts_by_ids(owner.conversation_id, [code_result_id])
    if not rows or rows[0].artifact_type != CODE_RESULT_ARTIFACT_TYPE or rows[0].state.get("discarded"):
        raise ValueError("Choose a JavaScript run in this conversation")
    prior = CodeExecutionResult.model_validate(rows[0].content)
    if prior.language != "javascript":
        raise ValueError("Only JavaScript source can be edited")
    # Bound expansion before allocating a replace-all result.
    matches = prior.code.count(old_text) if replace_all else 1
    if len(prior.code) + matches * (len(code) - len(old_text)) > MAX_CODE_CHARS:
        raise ValueError(f"Edited source exceeds {MAX_CODE_CHARS} characters")
    source, _ = replace_exact_text(prior.code, old_text, code, replace_all=replace_all)
    return source, prior.dataset.cache_id if prior.dataset else None


@tool(
    name=EXECUTE_CODE_TOOL_NAME,
    label="Code Execution",
    description=(
        "Run code in a fresh isolated sandbox to compute, transform data or verify logic. Prefer Python 3 "
        "(standard library, pandas, numpy) for calculations and analysis. Use synchronous JavaScript for JS logic "
        "and JSON transformations. No network, host files, environment, package installation or subprocesses. "
        "Assign a JSON-compatible answer to `result` (already declared in JavaScript). Use print or console.log "
        "for stdout. Python DataFrames and Series are converted to JSON. "
        f"Finish within {int(EXECUTION_TIMEOUT_SECONDS)} seconds. Show the code and output or error with the "
        'returned artifact_ids reference <artifact ref="art_xxx" />.'
    ),
    tags=["python", "javascript", "pandas", "numpy", "analysis", "statistics"],
    group="Data Processing",
    icon="code_bracket",
    auth=None,
    supports_async=False,
    cache="never",
    required_artifacts=(CODE_RESULT_ARTIFACT_TYPE,),
)
async def execute_code(
    language: CodeLanguage,
    code: AnalysisCode,
    dataset: CacheId | None = None,
    code_result_id: Annotated[str, Field(pattern=ARTIFACT_ID_PATTERN.pattern)] | None = None,
    old_text: AnalysisCode | None = None,
    replace_all: bool = False,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Run code in an isolated sandbox.

    Args:
        language: Runtime for this call.
        code: Source to run, or replacement text when editing. Assign the answer to `result`.
        dataset: Conversation dataset ID (cr_...), available as Python `df` or JavaScript `rows`.
        code_result_id: Edit a prior JavaScript run in this conversation, reusing its dataset. Returns a new run.
        old_text: Exact source to replace with code in that run, including whitespace.
        replace_all: Replace every match instead of requiring one unique match.
    """
    tenant_id = _require_tenant_id(runtime)
    owner = _require_result_owner(runtime)
    if code_result_id is not None or old_text is not None or replace_all:
        try:
            if language != "javascript" or not code_result_id or not old_text or dataset is not None:
                raise ValueError("To edit, use javascript with code_result_id, old_text and replacement code only")
            code, dataset = await _edit_source(owner, code_result_id, old_text, code, replace_all)
        except ValueError as exc:
            raise ToolError(str(exc), tool_name=EXECUTE_CODE_TOOL_NAME, error_type="CodeEditError") from exc
    table = _export_table(await _resolve_table(runtime, dataset), language) if dataset is not None else None
    run = await asyncio.to_thread(_run_in_sandbox, language=language, tenant_id=tenant_id, code=code, table=table)
    artifact_id = await _record_run(owner, language=language, code=code, run=run, table=table)
    if run.status == "error":
        raise _execution_error(run, {"artifact_ids": [artifact_id]})
    return {**_success_payload(run, table), "artifact_ids": [artifact_id]}


def _stats_code(columns: list[str] | None, include_correlations: bool) -> str:
    return f"""
import json
import numpy as np

columns = json.loads({json.dumps(columns)!r})
include_correlations = {include_correlations!r}
if columns is None:
    frame = df.select_dtypes(include=[np.number])
    if frame.columns.empty:
        raise ValueError("The dataset has no numeric columns; pass columns to analyze explicitly.")
else:
    missing = [name for name in columns if name not in df.columns]
    if missing:
        raise KeyError(f"Unknown columns {{missing}}; the dataset has {{list(df.columns)}}")
    frame = df[columns]
if frame.empty:
    raise ValueError("The dataset has no rows to analyze.")
missing_values = frame.isnull().sum()
result = {{
    "descriptive_stats": frame.describe(include="all").to_dict(),
    "data_info": {{
        "dtypes": frame.dtypes.astype(str).to_dict(),
        "missing_values": missing_values.to_dict(),
        "missing_percentages": (missing_values / len(frame) * 100).to_dict(),
    }},
    "shape": {{"rows": len(frame), "columns": len(frame.columns)}},
}}
if include_correlations:
    numeric = frame.select_dtypes(include=[np.number])
    result["correlations"] = numeric.corr().to_dict() if len(numeric.columns) > 1 else {{}}
"""


@tool(
    name=PYTHON_STATS_TOOL_NAME,
    label="Python Statistics",
    description=(
        "Summarize a cached dataset from this conversation (a cr_ cache id) with pandas in the isolated Python "
        "sandbox: descriptive statistics, dtypes, missing values, shape and (optionally) pairwise correlations of "
        "numeric columns. Without columns, every numeric column is analyzed; naming a column the dataset lacks "
        "is an error."
    ),
    tags=["python", "pandas", "statistics", "analysis"],
    group="Data Processing",
    icon="bar_chart",
    auth=None,
    supports_async=False,
    cache="never",
)
async def python_stats(
    dataset: CacheId,
    columns: StatsColumns | None = None,
    include_correlations: bool = True,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Compute descriptive statistics for a table in the Python sandbox.

    Args:
        dataset: cache_id (cr_...) of a dataset from this conversation.
        columns: Columns to analyze; every numeric column when omitted.
        include_correlations: Include pairwise correlations of the numeric columns.
    """
    tenant_id = _require_tenant_id(runtime)
    table = _export_table(await _resolve_table(runtime, dataset))
    run = await asyncio.to_thread(
        _run_in_sandbox,
        tenant_id=tenant_id,
        code=_stats_code(columns, include_correlations),
        table=table,
    )
    if run.status == "error":
        raise _execution_error(run, {})
    return _success_payload(run, table)
