"""Calculate before the shared conditional save; failures leave the prior artifact intact."""

import asyncio
import json
import os
import sys

from pydantic import ValidationError

from agentflow_core.core_paths import IMPORT_ROOT
from agentflow_core.spreadsheets import worker
from agentflow_core.spreadsheets.models import CalculationSnapshot, WorkbookInput
from agentflow_core.utils.subprocess_io import SubprocessOutputLimitError, communicate_bounded

_CALCULATIONS = asyncio.Semaphore(2)
# The worker prints one JSON reply. Its own limits bound that reply: at most 2,000,000 characters of cell text, each
# at most 12 bytes once JSON-escaped (24 MB), a 2 MB base64 export, and under 1.5 MB of framing for 20,000 cells.
MAX_WORKER_STDOUT_BYTES = 32 * 1024 * 1024
# stderr only ever carries an interpreter traceback; it is drained so the worker cannot block, then discarded.
MAX_WORKER_STDERR_BYTES = 1024 * 1024


class SpreadsheetCalculationError(ValueError):
    """Actionable preparation failure for the agent to correct before saving."""


async def prepare_spreadsheet(content: dict) -> dict:
    try:
        workbook = WorkbookInput.model_validate(content)
    except ValidationError as exc:
        raise SpreadsheetCalculationError(str(exc)) from exc
    payload = workbook.model_dump_json().encode()
    if len(payload) > 2_000_000:
        raise SpreadsheetCalculationError("Workbook input exceeds the 2 MB calculation limit.")
    async with _CALCULATIONS:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            worker.__name__,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # OpenBLAS reserves address space per core: on 16 cores that alone reaches the worker's memory limit.
            env={
                "PATH": os.defpath,
                "PYTHONPATH": str(IMPORT_ROOT),
                "PYTHONSAFEPATH": "1",
                "LANG": "C.UTF-8",
                "OPENBLAS_NUM_THREADS": "1",
            },
        )
        try:
            stdout, _stderr = await asyncio.wait_for(
                communicate_bounded(
                    process,
                    payload,
                    max_stdout_bytes=MAX_WORKER_STDOUT_BYTES,
                    max_stderr_bytes=MAX_WORKER_STDERR_BYTES,
                ),
                timeout=15,
            )
        except SubprocessOutputLimitError as exc:
            raise SpreadsheetCalculationError(
                "Calculation output exceeded its size limit. Use a smaller workbook or fewer calculated cells."
            ) from exc
        except (TimeoutError, asyncio.CancelledError) as exc:
            if process.returncode is None:
                process.kill()
            await process.wait()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise SpreadsheetCalculationError(
                "Calculation timed out. Use a smaller workbook or narrower formula ranges."
            ) from exc
    if process.returncode != 0:
        raise SpreadsheetCalculationError("Calculation could not finish within its resource limits.")
    try:
        result = json.loads(stdout)
        if isinstance(result, dict) and isinstance(result.get("error"), str) and result["error"]:
            raise SpreadsheetCalculationError(result["error"])
        if workbook.edit is not None and isinstance(result, dict):
            workbook = WorkbookInput.model_validate(result.pop("workbook", None))
        snapshot = CalculationSnapshot.model_validate(result)
    except (json.JSONDecodeError, UnicodeDecodeError, ValidationError) as exc:
        raise SpreadsheetCalculationError("Calculation returned invalid results. Please retry.") from exc
    return {**workbook.model_dump(mode="json"), "calculation": snapshot.model_dump(mode="json")}
