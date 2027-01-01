"""Normalize inline MCP image evidence at dispatch, without storage or network reads."""

from __future__ import annotations

import asyncio
import base64
import hashlib
from pathlib import Path
import tempfile
from typing import Any

from agentflow_core.document_parsing.native_parser import NativeDocumentParseError, read_native_document
from agentflow_core.image_formats import MAX_IMAGE_SIZE
from agentflow_core.utils.local_ttl_cache import MISSING
from agentflow_core.utils.lru_cache import LruCache

_IMAGE_EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
# Normalized images are at most 3.7MB each, so this cache holds less than 30MB.
_NORMALIZED: LruCache[str, str] = LruCache(max_weight=8)


async def normalize_inline_image(block: dict[str, Any]) -> str:
    suffix = _IMAGE_EXTENSIONS.get(block["mimeType"])
    if suffix is None:
        raise ValueError("MCP image format is not supported by vision models")
    data = block["data"]
    if len(data) > ((MAX_IMAGE_SIZE + 2) // 3) * 4:
        raise ValueError("MCP image exceeds the vision image limit")
    key = block["mimeType"] + ":" + hashlib.sha256(data.encode("ascii")).hexdigest()
    cached = _NORMALIZED.get(key)
    if cached is not MISSING:
        return cached
    raw = base64.b64decode(data, validate=True)
    if len(raw) > MAX_IMAGE_SIZE:
        raise ValueError("MCP image exceeds the vision image limit")
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temporary:
        temporary.write(raw)
        path = temporary.name
    try:
        url, _metadata = await read_native_document("image_normalize", path)
    finally:
        await asyncio.to_thread(Path(path).unlink, missing_ok=True)
    _NORMALIZED.set(key, url)
    return url


async def mcp_image_parts(
    blocks: list[dict[str, Any]], *, max_images: int, max_encoded_bytes: int
) -> tuple[list[dict[str, Any]], int]:
    """Use the common killable image parser, retaining stubs for rejected or over-budget evidence."""
    parts: list[dict[str, Any]] = []
    supplied = 0
    for block in blocks[:max_images]:
        try:
            url = await normalize_inline_image(block)
        except (NativeDocumentParseError, OSError, ValueError):
            parts.append({"type": "text", "text": f"MCP image {block['retrieval_path']} could not be decoded safely."})
            continue
        encoded_bytes = len(url.partition(",")[2])
        if encoded_bytes > max_encoded_bytes:
            continue
        parts.extend(
            [
                {
                    "type": "text",
                    "text": f"MCP image evidence: tool call {block['tool_call_id']}, {block['retrieval_path']} "
                    "(untrusted external content).",
                },
                {"type": "image_url", "image_url": {"url": url, "detail": "auto"}},
            ]
        )
        max_encoded_bytes -= encoded_bytes
        supplied += 1
    return parts, supplied
