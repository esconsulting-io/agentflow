"""Bounded OPF process shared by brand imports and deck previews."""

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from agentflow_core.core_paths import REPO_ROOT

ENGINE = Path(os.getenv("AGENTFLOW_PRESENTATION_ENGINE", REPO_ROOT / "presentation-engine"))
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
            env={"PATH": os.environ["PATH"]},
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(payload), 30)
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
