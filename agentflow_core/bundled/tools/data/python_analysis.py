"""Python data-analysis tools that run model-written code on Pyodide inside the SugarBun sandbox.

Each call runs on the tenant's warm sandbox worker (``SandboxWorkerPool.run_python``): a SugarBun worker that may
read only the vendored Pyodide assets and has no network, environment, subprocess or write access. A cached
dataset named by ``dataset`` (a ``cr_`` id from the conversation) is sent to the sandbox as CSV, bounded by
``MAX_TABLE_ROWS`` and ``MAX_TABLE_CSV_BYTES``, and loaded as the pandas DataFrame ``df``. Every python_analysis
run that reaches the sandbox is recorded as a ``python_execution_result`` artifact the user can open.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import time
from typing import Annotated, Any, Literal

from pydantic import Field

from agentflow_core import ToolRuntimeContext
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.bundled.artifacts.python_execution_result.content import PythonDatasetInput, PythonExecutionResult
from agentflow_core.config.database_pool import parse_env_int
from agentflow_core.dataset_store import DatasetUnavailableError, ResolvedDataset, resolve_dataset
from agentflow_core.decorators import tool
from agentflow_core.exceptions import ToolError
from agentflow_core.security.redaction import redact_text
from agentflow_core.tools.sandbox.worker_pool import SandboxWorkerTimeoutError, get_sandbox_worker_pool

PYTHON_ANALYSIS_TOOL_NAME = "python_analysis"
PYTHON_STATS_TOOL_NAME = "python_stats"
PYTHON_RESULT_ARTIFACT_TYPE = "python_execution_result"
MAX_CODE_CHARS = 200_000
MAX_STDOUT_CHARS = 100_000
MAX_TABLE_ROWS = 500_000
MAX_TABLE_CSV_BYTES = 16 * 1024 * 1024
EXECUTION_TIMEOUT_SECONDS = 60.0
WORKER_STARTUP_TIMEOUT_SECONDS = float(parse_env_int("SANDBOX_PYTHON_STARTUP_TIMEOUT_SECONDS", 60, minimum=1))

CacheId = Annotated[str, Field(pattern=r"^cr_[a-f0-9]{12}$")]
AnalysisCode = Annotated[str, Field(min_length=1, max_length=MAX_CODE_CHARS)]
StatsColumns = Annotated[list[str], Field(min_length=1)]


@dataclass(frozen=True, slots=True)
class _TableInput:
    cache_id: str
    csv: str
    rows: int
    truncated: bool


async def _resolve_table(runtime: ToolRuntimeContext, cache_id: str) -> ResolvedDataset:
    conversation_id = runtime.conversation.conversation_id
    if not conversation_id:
        raise ToolError(
            "python_analysis needs a conversation to read a cached dataset",
            tool_name=PYTHON_ANALYSIS_TOOL_NAME,
            error_type="PythonAnalysisNoConversation",
        )
    try:
        resolved = await resolve_dataset(conversation_id, cache_id)
    except DatasetUnavailableError as exc:
        raise ToolError(
            str(exc), tool_name=PYTHON_ANALYSIS_TOOL_NAME, error_type="PythonAnalysisDatasetUnavailable"
        ) from exc
    if resolved is None:
        raise ToolError(
            f"{cache_id} is not a cached dataset issued in this conversation",
            tool_name=PYTHON_ANALYSIS_TOOL_NAME,
            error_type="PythonAnalysisDatasetNotFound",
        )
    return resolved


def _export_table(resolved: ResolvedDataset) -> _TableInput:
    """Encode a cached dataset as CSV, rejecting datasets over the row or byte limit."""
    rows = len(resolved.dataset.rows)
    if rows > MAX_TABLE_ROWS:
        raise ToolError(
            f"Dataset {resolved.cache_id} has {rows:,} rows; python_analysis accepts at most {MAX_TABLE_ROWS:,}. "
            "Aggregate or filter it first.",
            tool_name=PYTHON_ANALYSIS_TOOL_NAME,
            error_type="PythonAnalysisInputTooLarge",
        )
    import pandas as pd  # noqa: PLC0415  # LAYER-1[optional-sdk]: pandas loads only when a dataset is handed to the sandbox

    frame = pd.DataFrame(resolved.dataset.rows, columns=resolved.dataset.column_names)
    csv_text = frame.to_csv(index=False)
    csv_bytes = len(csv_text.encode("utf-8"))
    if csv_bytes > MAX_TABLE_CSV_BYTES:
        raise ToolError(
            f"Dataset {resolved.cache_id} is {csv_bytes:,} bytes as CSV; python_analysis accepts at most "
            f"{MAX_TABLE_CSV_BYTES:,}. Select fewer columns or rows first.",
            tool_name=PYTHON_ANALYSIS_TOOL_NAME,
            error_type="PythonAnalysisInputTooLarge",
        )
    return _TableInput(cache_id=resolved.cache_id, csv=csv_text, rows=rows, truncated=resolved.truncated)


@dataclass(frozen=True, slots=True)
class _SandboxRun:
    status: Literal["success", "error"]
    result: Any
    error: str | None
    stdout: str
    stdout_truncated: bool
    execution_time: float


def _run_in_sandbox(*, tenant_id: str, code: str, table: _TableInput | None) -> _SandboxRun:
    params = {
        "code": code,
        "table_csv": table.csv if table is not None else None,
        "max_output_chars": MAX_STDOUT_CHARS,
    }
    start = time.monotonic()
    try:
        outcome = get_sandbox_worker_pool().run_python(
            tenant_id=tenant_id,
            params=params,
            timeout=EXECUTION_TIMEOUT_SECONDS,
            startup_timeout=WORKER_STARTUP_TIMEOUT_SECONDS,
        )
    except SandboxWorkerTimeoutError as exc:
        raise ToolError(
            f"Python analysis stopped: {exc}. The sandbox worker was terminated.",
            tool_name=PYTHON_ANALYSIS_TOOL_NAME,
            error_type="PythonAnalysisTimeout",
        ) from exc
    elapsed = time.monotonic() - start
    if not isinstance(outcome, dict) or outcome.get("status") not in {"success", "error"}:
        raise RuntimeError(
            f"Python sandbox returned an unexpected payload: {redact_text(repr(outcome), max_chars=500)}"
        )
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
        redact_text(f"Python execution failed:\n{run.error}", max_chars=4000),
        tool_name=PYTHON_ANALYSIS_TOOL_NAME,
        error_type="PythonAnalysisError",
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
            "python_analysis needs a conversation message to record its result",
            tool_name=PYTHON_ANALYSIS_TOOL_NAME,
            error_type="PythonAnalysisNoConversation",
        )
    return _ResultOwner(conversation_id=conversation_id, message_id=message_id)


async def _record_run(owner: _ResultOwner, *, code: str, run: _SandboxRun, table: _TableInput | None) -> str:
    """Persist the run as a python_execution_result artifact and return its id."""
    content = PythonExecutionResult(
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
            else PythonDatasetInput(cache_id=table.cache_id, rows=table.rows, truncated=table.truncated)
        ),
    ).model_dump()
    artifact = await ArtifactService.create_artifact(
        conversation_id=owner.conversation_id,
        artifact_type=PYTHON_RESULT_ARTIFACT_TYPE,
        content=content,
        created_by_part_id=owner.message_id,
    )
    return artifact.id


def _require_tenant_id(runtime: ToolRuntimeContext) -> str:
    tenant_id = runtime.identity.tenant_id
    if not tenant_id:
        raise ToolError(
            "python_analysis requires a tenant context",
            tool_name=PYTHON_ANALYSIS_TOOL_NAME,
            error_type="PythonAnalysisNoTenant",
        )
    return tenant_id


@tool(
    name=PYTHON_ANALYSIS_TOOL_NAME,
    label="Python Analysis",
    description=(
        "Run Python 3 code with pandas and numpy in an isolated sandbox for calculations and data analysis. "
        "Pass dataset (a cr_ cache id of a dataset from this conversation) to load it as the pandas DataFrame "
        "`df`; date and time columns arrive as ISO strings. Assign the answer "
        "to `result` (numbers, strings, lists, dicts, DataFrames and Series are returned as JSON); print() output "
        "is returned as stdout. The sandbox has no network, files, environment or subprocesses; only the "
        "Python standard library, numpy and pandas are installed. Each call starts with fresh variables and "
        f"must finish within {int(EXECUTION_TIMEOUT_SECONDS)} seconds. Every run, including one whose code raised, "
        "returns artifact_ids; to show the user the code and its output, present that exact reference with "
        '<artifact ref="art_xxx" />.'
    ),
    tags=["python", "pandas", "numpy", "analysis", "statistics"],
    group="Data Processing",
    icon="code_bracket",
    auth=None,
    supports_async=False,
    cache="never",
    required_artifacts=(PYTHON_RESULT_ARTIFACT_TYPE,),
)
async def python_analysis(
    code: AnalysisCode,
    dataset: CacheId | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Run analysis code in the Python sandbox.

    Args:
        code: Python source to run. Assign the answer to `result`.
        dataset: Optional cache_id (cr_...) of a dataset from this conversation, loaded as the DataFrame `df`.
    """
    tenant_id = _require_tenant_id(runtime)
    owner = _require_result_owner(runtime)
    table = _export_table(await _resolve_table(runtime, dataset)) if dataset is not None else None
    run = await asyncio.to_thread(_run_in_sandbox, tenant_id=tenant_id, code=code, table=table)
    artifact_id = await _record_run(owner, code=code, run=run, table=table)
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
