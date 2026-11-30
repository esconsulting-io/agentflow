"""Conservative final-turn selection for connection-owned snapshot projection."""

from typing import Any

from framework.database._conversation_recovery_mixin import ConversationRecoverySource
from framework.database.base import (
    CONVERSATION_RUN_OPEN_STATUSES,
    ConversationPartData,
    split_compare_variant_root_call_id,
)


def tail_scope(parts: list[ConversationPartData]) -> tuple[str, int, str] | None:
    users = [part for part in parts if part.part_type == "user" and part.parent_call_id is None]
    if not users:
        return None
    anchor = max(users, key=lambda part: part.seq)
    if any(anchor.extra_metadata.get(key) for key in ("hidden", "ui_hidden", "fully_hidden")):
        return None
    tail = [part for part in parts if part.seq >= anchor.seq]
    roots = {part.root_call_id for part in tail if part.part_type in {"agent_text", "agent_reasoning"}}
    if len(roots) != 1:
        return None
    root = next(iter(roots))
    if not root or split_compare_variant_root_call_id(root):
        return None
    for part in tail:
        if part.id == anchor.id:
            continue
        if part.root_call_id != root or part.extra_metadata.get("background"):
            return None
        if part.parent_call_id is None and part.part_type not in {"agent_text", "agent_reasoning", "agent_request"}:
            return None
    return anchor.id, anchor.seq, root


def incremental_tail_parts(
    source: ConversationRecoverySource, previous: dict[str, Any] | None, controls: dict[str, Any]
) -> list[ConversationPartData] | None:
    if previous is None or previous.get("_projection_controls") != controls or source.changed_metric_ids:
        return None
    preceding_source = previous.get("_recovery_source")
    if preceding_source is None or preceding_source.trace_references != source.trace_references:
        return None
    scope = previous.get("_tail_scope")
    if scope is None:
        return None
    if any(
        run["status"] in CONVERSATION_RUN_OPEN_STATUSES and run.get("root_call_id") != scope[2]
        for run in controls["runs"]
    ):
        return None
    if any(
        part.seq < scope[1]
        and (
            part.status in {"pending", "running", "streaming"} or part.extra_metadata.get("stream_state") == "streaming"
        )
        for part in source.hydrated_parts
    ):
        return None
    current = [part for part in source.hydrated_parts if part.seq >= scope[1]]
    if tail_scope(current) != scope:
        return None
    old_ids = {part.id for part in previous["_projection_parts"].values() if part.seq >= scope[1]}
    if source.changed_part_ids - old_ids - {part.id for part in current}:
        return None
    return current
