"""Bounded OPF process shared by brand imports and deck previews."""

import asyncio
import json
from pathlib import Path
from typing import Any

from agentflow_core.config.environment import AGENTFLOW_PRESENTATION_ENGINE, process_environment
from agentflow_core.core_paths import REPO_ROOT
from agentflow_core.utils.subprocess_io import SubprocessOutputLimitError, communicate_bounded

ENGINE = Path(AGENTFLOW_PRESENTATION_ENGINE.get(str(REPO_ROOT / "presentation-engine")))
_slots = asyncio.Semaphore(2)


async def run_presentation(payload: bytes) -> dict[str, Any]:
    async with _slots:
        proc = await asyncio.create_subprocess_exec(
            "node",
            "--max-old-space-size=512",
            "run.mjs",
            cwd=ENGINE,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={"PATH": process_environment()["PATH"]},
        )
        try:
            stdout, _ = await asyncio.wait_for(
                communicate_bounded(proc, payload, max_stdout_bytes=64 * 1024 * 1024, max_stderr_bytes=65536), 30
            )
        except SubprocessOutputLimitError as exc:
            raise ValueError("Presentation exceeded the render output limit") from exc
        except TimeoutError as exc:
            raise ValueError("Presentation took too long to render") from exc
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    if proc.returncode:
        raise ValueError("OpenPresentation failed to process the document")
    result = json.loads(stdout)
    if "error" in result:
        raise ValueError(result["error"][:900])
    return result
