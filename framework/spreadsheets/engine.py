"""Calculate before the shared conditional save; failures leave the prior artifact intact."""

import asyncio
import json
import os
from pathlib import Path
import sys

from pydantic import ValidationError

from framework.spreadsheets.models import CalculationSnapshot, WorkbookInput

_CALCULATIONS = asyncio.Semaphore(2)
# Worker subprocesses run from the repository root so `-m framework...` resolves.
_REPO_ROOT = str(Path(__file__).resolve().parents[2])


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
            "framework.spreadsheets.worker",
            cwd=_REPO_ROOT,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={"PATH": os.defpath, "LANG": "C.UTF-8"},
        )
        try:
            stdout, _stderr = await asyncio.wait_for(process.communicate(payload), timeout=15)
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
        snapshot = CalculationSnapshot.model_validate(result)
    except (json.JSONDecodeError, UnicodeDecodeError, ValidationError) as exc:
        raise SpreadsheetCalculationError("Calculation returned invalid results. Please retry.") from exc
    return {**workbook.model_dump(mode="json"), "calculation": snapshot.model_dump(mode="json")}
