import asyncio
import json
import os
from pathlib import Path
import re
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentflow_core.artifacts.generation_errors import AuthoredArtifactValidationError
from agentflow_core.artifacts.markers import ARTIFACT_ID_PATTERN
from agentflow_core.attachment_policy import validate_attachment_file_id
from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.core_paths import REPO_ROOT
from agentflow_core.first_party.brand import fonts
from agentflow_core.utils.redis_pool import get_shared_redis

_ENGINE = Path(os.getenv("AGENTFLOW_PRESENTATION_ENGINE", REPO_ROOT / "presentation-engine"))
_slots = asyncio.Semaphore(2)


def references(document: dict[str, Any]) -> set[str]:
    refs: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                walk(item)
        if isinstance(value, dict):
            for key, child in value.items():
                if key == "image" and isinstance(child, str):
                    raise ValueError("Use an image object with an authorized src")
                if key == "src" and isinstance(child, str) and child.startswith("file:"):
                    refs.add(validate_attachment_file_id(child[5:]))
                elif key == "src":
                    if (
                        not isinstance(child, str)
                        or not child.startswith("artifact:")
                        or not ARTIFACT_ID_PATTERN.fullmatch(child[9:])
                    ):
                        raise ValueError(
                            "Use artifact:art_… for image sources. Remote or local files are not supported."
                        )
                    refs.add(child[9:])
                walk(child)

    walk(document)
    return refs


class Figure(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["chart", "metric", "table", "kpi_card", "generated_image"]
    content: dict[str, Any]


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    title: str = Field(min_length=1, max_length=160, pattern=r"\S")
    document: dict[str, Any]

    @model_validator(mode="after")
    def check_document(self) -> "Source":
        slides = self.document.get("slides")
        if not isinstance(slides, list) or not 1 <= len(slides) <= 60:
            raise ValueError("Provide 1 to 60 slides")
        if any(
            not isinstance(s, dict)
            or not isinstance(s.get("id"), str)
            or not s["id"]
            or not isinstance(s.get("notes", ""), str)
            for s in slides
        ) or len({s["id"] for s in slides}) != len(slides):
            raise ValueError("Give each slide a unique string id and optional plain text notes")
        if "assets" in self.document:
            raise ValueError("Use conversation images instead of an external assets manifest")
        references(self.document)
        return self


class DeckContent(Source):
    snapshots: dict[str, Figure] | None = None

    @model_validator(mode="after")
    def check_figures(self) -> "DeckContent":
        if references(self.document) != set(self.snapshots or {}):
            raise ValueError("Each reference needs a saved figure")
        return self


async def save_preview(conversation: str, deck: dict[str, Any]) -> str | None:
    tenant = get_tenant_id()
    if not tenant or not conversation:
        return None
    cache = await get_shared_redis()
    if cache is None:
        return None
    key = uuid4().hex
    await cache.set(f"presentation:{tenant}:{conversation}:{key}", json.dumps(deck), ex=3600)
    return key


async def read_preview(conversation: str, key: str) -> dict[str, Any]:
    tenant = get_tenant_id()
    if not tenant or not conversation or not re.fullmatch("[a-f0-9]{32}", key):
        raise AuthoredArtifactValidationError("Invalid presentation preview")
    cache = await get_shared_redis()
    raw = await cache.get(f"presentation:{tenant}:{conversation}:{key}") if cache is not None else None
    if not raw:
        raise AuthoredArtifactValidationError("Preview expired or unavailable. Preview again in this conversation.")
    return DeckContent.model_validate_json(raw).model_dump()


async def render(
    document: dict[str, Any],
    start: int | None = None,
    *,
    topic: str | None = None,
    view: str = "slides",
    pictures: dict[str, str] | None = None,
) -> dict[str, Any]:
    payload = json.dumps({"document": document, "start": start}, ensure_ascii=False, allow_nan=False).encode()
    if len(payload) > 500_000:
        raise AuthoredArtifactValidationError("Presentation source exceeds 500 KB")
    tenant = get_tenant_id()
    design = document.get("design")
    scheme = design.get("fontScheme") if isinstance(design, dict) else None
    families = [name for name in scheme.values() if isinstance(name, str)][:8] if isinstance(scheme, dict) else []
    faces = await fonts.faces(tenant, families) if tenant and not topic and families else []
    payload = json.dumps(
        {
            "document": document,
            "start": start,
            "topic": topic,
            "view": view,
            "pictures": pictures or {},
            "faces": [face.model_dump() for face in faces],
        },
        ensure_ascii=False,
        allow_nan=False,
    ).encode()
    async with _slots:
        proc = await asyncio.create_subprocess_exec(
            "node",
            "--max-old-space-size=512",
            "run.mjs",
            cwd=_ENGINE,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={"PATH": os.environ["PATH"]},
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(payload), 30)
        except TimeoutError as exc:
            raise AuthoredArtifactValidationError("Presentation took too long to render") from exc
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    if proc.returncode:
        raise AuthoredArtifactValidationError("OpenPresentation failed to process the document")
    result = json.loads(stdout)
    if "error" in result:
        raise AuthoredArtifactValidationError(result["error"][:900])
    return result
