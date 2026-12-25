"""Conservative final-turn selection for connection-owned snapshot projection."""

from collections.abc import Mapping

from agentflow_core.database.base import (
    CONVERSATION_RUN_OPEN_STATUSES,
    ConversationPartData,
    split_compare_variant_root_call_id,
)
from agentflow_core.database.conversation_recovery import ConversationRecoverySource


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


def _snapshot_scope(value: object) -> tuple[str, int, str] | None:
    """The ``tail_scope`` a previous snapshot recorded, or None when it recorded none."""
    match value:
        case (str() as anchor_id, int() as anchor_seq, str() as root):
            return anchor_id, anchor_seq, root
        case _:
            return None


def incremental_tail_parts(
    source: ConversationRecoverySource, previous: Mapping[str, object] | None, controls: Mapping[str, object]
) -> list[ConversationPartData] | None:
    """The final turn's parts when only it changed since ``previous``; None to project the whole conversation.

    ``previous`` is the last emitted snapshot (its ``_projection_*``, ``_recovery_source`` and ``_tail_scope`` keys)
    and ``controls`` the projection controls this snapshot is built with.
    """
    if previous is None or previous.get("_projection_controls") != controls or source.changed_metric_ids:
        return None
    preceding_source = previous.get("_recovery_source")
    if (
        not isinstance(preceding_source, ConversationRecoverySource)
        or preceding_source.trace_references != source.trace_references
    ):
        return None
    scope = _snapshot_scope(previous.get("_tail_scope"))
    if scope is None:
        return None
    runs = controls["runs"]
    if not isinstance(runs, list) or any(
        not isinstance(run, Mapping)
        or (run["status"] in CONVERSATION_RUN_OPEN_STATUSES and run.get("root_call_id") != scope[2])
        for run in runs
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
    projected_parts = previous["_projection_parts"]
    if not isinstance(projected_parts, Mapping):
        return None
    old_ids = {
        part.id for part in projected_parts.values() if isinstance(part, ConversationPartData) and part.seq >= scope[1]
    }
    if source.changed_part_ids - old_ids - {part.id for part in current}:
        return None
    return current
