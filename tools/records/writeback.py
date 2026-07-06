from __future__ import annotations

from typing import Any

from framework.exceptions import ToolError


def writeback_from_outbox(outbox: Any, *, tool_name: str) -> dict[str, Any]:
    if not isinstance(outbox, dict):
        raise ToolError(f"{tool_name} response did not include outbox status", tool_name=tool_name)

    status = outbox.get("status")
    targets = outbox.get("targetSourceSystems")
    ids = outbox.get("ids")
    if (
        not isinstance(status, str)
        or not isinstance(targets, list)
        or not all(isinstance(target, str) for target in targets)
        or not isinstance(ids, list)
        or not all(isinstance(outbox_id, str) for outbox_id in ids)
    ):
        raise ToolError(f"{tool_name} response included malformed outbox status", tool_name=tool_name)

    return {
        "status": status,
        "target_crms": targets,
        "ids": ids,
    }
