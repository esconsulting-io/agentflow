"""Block-level digesting of a post-transform provider request body.

A provider prompt cache is a prefix cache: it reads bytes from the front of the
assembled request until the first byte that differs from the cached copy. To
prove a change keeps that prefix stable you have to compare two requests
*block by block* and name the first block that moved -- a whole-body hash only
tells you that something changed.

These helpers do that. They are shared by the cache-attribution tests under
``tests/component/`` and by the experiment scripts under
``scripts/experiments/`` that produced the original measurements; the tests own
them because the tests are the durable consumer.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

__all__ = [
    "cache_control_positions",
    "digest_body",
    "digest_json",
    "first_divergence",
]


def digest_json(value: Any) -> str:
    """SHA-256 of a JSON value with its object key order preserved.

    A provider renders an object's keys in the order it receives them, so two
    ``tool_use`` inputs holding the same arguments in a different key order are
    different prompts and a cached prefix stops at the first of them. A
    key-sorting digest would report those two requests as identical.
    """
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _block_text_len(block: Any) -> int:
    if isinstance(block, str):
        return len(block)
    return len(json.dumps(block, sort_keys=True, ensure_ascii=False))


def _without_cache_control(value: Any) -> Any:
    """Recursively drop ``cache_control`` markers from a block."""
    if isinstance(value, dict):
        return {k: _without_cache_control(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_without_cache_control(item) for item in value]
    return value


def _collect_cache_control(value: Any, prefix: str = "") -> list[dict[str, Any]]:
    """Collect every ``cache_control`` marker in a block with its relative path.

    LiteLLM's Anthropic adapter rewrites a chat ``tool`` message into a user
    ``tool_result`` block, and the ``cache_control`` marker AgentFlow placed on
    the message content ends up *nested* at ``tool_result.content[i]``. A
    top-level-only scan would report the history breakpoint as absent.
    """
    found: list[dict[str, Any]] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "cache_control":
                found.append({"at": prefix or ".", "cache_control": item})
            else:
                found.extend(_collect_cache_control(item, f"{prefix}.{key}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_collect_cache_control(item, f"{prefix}[{index}]"))
    return found


def _describe_block(block: Any) -> tuple[str, str, int, list[dict[str, Any]]]:
    """Return ``(type, content_sha256, char_len, cache_control_markers)``.

    ``cache_control`` is excluded from the digest on purpose: a breakpoint
    marker is not prompt content, so moving one must not read as a content
    divergence. Marker placement is recorded separately, at any nesting depth.
    """
    if isinstance(block, str):
        return "text", digest_json(block), len(block), []
    markers = _collect_cache_control(block)
    stripped = _without_cache_control(block)
    block_type = str(block.get("type", "unknown")) if isinstance(block, dict) else type(block).__name__
    return block_type, digest_json(stripped), _block_text_len(stripped), markers


def _system_block_label(block: Any) -> str:
    text = block.get("text", "") if isinstance(block, dict) else str(block)
    if "<request_context>" in text:
        return "runtime_context(datetime)"
    return "static_system"


def digest_body(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten a post-transform Anthropic body into ordered block digests.

    Order matches how Anthropic assembles the cache prefix: tools, then
    ``system[]``, then ``messages[]`` content blocks.
    """
    seq: list[dict[str, Any]] = []

    for index, tool in enumerate(body.get("tools") or []):
        block_type, digest, length, markers = _describe_block(tool)
        name = tool.get("name") if isinstance(tool, dict) else None
        seq.append(
            {
                "path": f"tools[{index}]",
                "section": "tools",
                "label": name or block_type,
                "type": "tool",
                "sha256": digest,
                "char_len": length,
                "cache_control": markers,
            }
        )

    system = body.get("system") or []
    if isinstance(system, str):
        system = [system]
    for index, block in enumerate(system):
        block_type, digest, length, markers = _describe_block(block)
        seq.append(
            {
                "path": f"system[{index}]",
                "section": "system",
                "label": _system_block_label(block),
                "type": block_type,
                "sha256": digest,
                "char_len": length,
                "cache_control": markers,
            }
        )

    for m_index, message in enumerate(body.get("messages") or []):
        role = message.get("role", "?") if isinstance(message, dict) else "?"
        content = message.get("content") if isinstance(message, dict) else None
        blocks = content if isinstance(content, list) else [content]
        for b_index, block in enumerate(blocks):
            block_type, digest, length, markers = _describe_block(block)
            seq.append(
                {
                    "path": f"messages[{m_index}].content[{b_index}]",
                    "section": "messages",
                    "label": f"{role}:{block_type}",
                    "type": block_type,
                    "sha256": digest,
                    "char_len": length,
                    "cache_control": markers,
                }
            )

    return seq


def first_divergence(previous: list[dict[str, Any]], current: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the first block where two ordered digest sequences differ."""
    for index in range(min(len(previous), len(current))):
        before, after = previous[index], current[index]
        if before["sha256"] != after["sha256"] or before["path"] != after["path"]:
            return {
                "index": index,
                "section": after["section"],
                "path": after["path"],
                "label": after["label"],
                "previous_path": before["path"],
                "previous_label": before["label"],
                "kind": "changed",
            }
    if len(current) > len(previous):
        appended = current[len(previous)]
        return {
            "index": len(previous),
            "section": appended["section"],
            "path": appended["path"],
            "label": appended["label"],
            "kind": "appended",
        }
    if len(current) < len(previous):
        return {"index": len(current), "section": "messages", "path": None, "label": None, "kind": "truncated"}
    return {"index": None, "section": None, "path": None, "label": None, "kind": "identical"}


def cache_control_positions(seq: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """List every breakpoint on the wire, with its block path and nesting."""
    return [
        {
            "path": block["path"] + ("" if marker["at"] == "." else marker["at"]),
            "label": block["label"],
            "cache_control": marker["cache_control"],
        }
        for block in seq
        for marker in block["cache_control"]
    ]
