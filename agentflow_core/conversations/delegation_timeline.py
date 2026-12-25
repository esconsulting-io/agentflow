"""Project execution attempts into one user-facing delegation without changing the stored trace."""

from typing import Any

from agentflow_core.utils.json_types import JsonObject


def project_delegation_timelines(messages: list[JsonObject]) -> list[JsonObject]:
    events = [event for message in messages for event in message.get("unifiedEvents", [])]
    starts = {
        event["call_id"]: event
        for event in events
        if event["type"] == "start" and event.get("call_type") == "sub_agent"
    }
    by_task = {
        event["metadata"]["task_id"]: event for event in starts.values() if event.get("metadata", {}).get("task_id")
    }
    anchors: dict[str, str] = {}
    latest: dict[str, dict[str, Any]] = {}
    for event in sorted(starts.values(), key=lambda event: event["seq"]):
        predecessor = by_task.get(event.get("metadata", {}).get("continued_from_task_id"))
        if predecessor is None:
            continue
        previous_call: str = predecessor["call_id"]
        anchor = anchors.get(previous_call, previous_call)
        anchors[event["call_id"]] = anchor
        latest[anchor] = event
    if not anchors:
        return messages

    parents = {event["call_id"]: event.get("parent_call_id") for event in events if event["type"] == "start"}
    owners: dict[str, str | None] = {**anchors, **{anchor: anchor for anchor in latest}}

    def owner(call_id: str) -> str | None:
        path = []
        seen: set[str] = set()
        candidate: str | None = call_id
        while candidate is not None and candidate not in owners:
            if candidate in seen:
                raise ValueError("Cyclic execution ancestry in delegation timeline")
            path.append(candidate)
            seen.add(candidate)
            candidate = parents.get(candidate)
        result = owners.get(candidate) if candidate is not None else None
        for item in path:
            owners[item] = result
        return result

    locations = {
        event["call_id"]: index
        for index, message in enumerate(messages)
        for event in message.get("unifiedEvents", [])
        if event["type"] == "start" and event["call_id"] in latest
    }
    projected = [
        {**message, "unifiedEvents": []} if "unifiedEvents" in message else dict(message) for message in messages
    ]
    text_calls = {
        event["call_id"]
        for event in events
        if event["type"] == "delta"
        and isinstance(event.get("content"), str)
        and (event.get("metadata") or {}).get("content_type") != "reasoning"
    }
    for index, message in enumerate(messages):
        for event in message.get("unifiedEvents", []):
            anchor = owner(event["call_id"])
            if anchor is None:
                projected[index]["unifiedEvents"].append(event)
                continue
            call = event["call_id"]
            original = starts[anchor]
            current = latest[anchor]
            if call in anchors and event["type"] == "start":
                continue
            if call in starts and event["type"] in {"end", "error"} and call != current["call_id"]:
                # Older history may have a terminal result without streamed text. Keep that reply,
                # but its terminal status must not mark the successor's pending reply as completed.
                result = event.get("content", {}).get("result") if isinstance(event.get("content"), dict) else None
                if call in text_calls or result is None or event["type"] == "error":
                    continue
                event = {**event, "type": "delta", "content": result}
            metadata = dict(event.get("metadata") or {})
            if event is original:
                metadata.update({key: current["metadata"][key] for key in ("execution_status", "task_id")})
            parent_call_id: str | None = event.get("parent_call_id")
            folded = {
                **event,
                "call_id": anchors.get(call, call),
                "parent_call_id": (
                    original.get("parent_call_id")
                    if call in anchors
                    else anchors.get(parent_call_id, parent_call_id)
                    if parent_call_id is not None
                    else None
                ),
                "root_call_id": original.get("root_call_id"),
                "metadata": metadata,
            }
            projected[locations[anchor]]["unifiedEvents"].append(folded)
    for message in projected:
        if "unifiedEvents" in message:
            message["unifiedEvents"].sort(key=lambda event: event["seq"])
    return projected
