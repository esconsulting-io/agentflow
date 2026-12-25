"""Retained CRM/task/calendar demo simulation for legacy eval environment registrations.

The generic dispatcher does not interpret these business shapes. Existing v1/v2
registrations retain this owner until they explicitly choose generic_v1.
"""

from __future__ import annotations

import copy
from typing import Any, NoReturn

from agentflow_core.evals.actor import eval_actor_name, eval_actor_subject
from agentflow_core.evals.environments import EvalEnvironmentInteractionOutcome, EvalEnvironmentInteractionRequest
from agentflow_core.evals.errors import EvalEnvironmentDispatchError
from agentflow_core.evals.eval_accounts import resolve_eval_record_key

_ENTITY_LOOKUP_KEYS = frozenset(
    {
        "account_id",
        "contact_id",
        "email_id",
        "meeting_id",
        "meeting_uuid",
        "opportunity_id",
        "record_id",
        "thread_id",
    }
)


def _has_explicit_entity_lookup(arguments: dict[str, Any]) -> bool:
    """True when the call already named a specific record id."""
    for key in _ENTITY_LOOKUP_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return True
        if isinstance(value, list) and any(isinstance(item, str) and item.strip() for item in value):
            return True
    return False


def _deleted_task_ids(session_state: dict[str, Any]) -> set[str]:
    deleted = session_state.get("_deleted_tasks")
    if not isinstance(deleted, list):
        return set()
    return {item for item in deleted if isinstance(item, str) and item}


def _effective_task_entries(
    state_updates: dict[str, Any],
    initial_state: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Merge initial environment tasks with session writes and deletions."""
    base = copy.deepcopy(initial_state.get("tasks") or {})
    if not isinstance(base, dict):
        base = {}
    updates = state_updates.get("tasks")
    if isinstance(updates, dict):
        for task_id, patch in updates.items():
            if not isinstance(task_id, str) or not isinstance(patch, dict):
                continue
            existing = base.get(task_id)
            if isinstance(existing, dict):
                merged = copy.deepcopy(existing)
                merged.update(copy.deepcopy(patch))
                base[task_id] = merged
            else:
                base[task_id] = copy.deepcopy(patch)
    for task_id in _deleted_task_ids(state_updates):
        base.pop(task_id, None)
    return base


_TASK_RECORD_TYPES = {
    "account": "account",
    "accounts": "account",
    "contact": "contact",
    "contacts": "contact",
    "opportunity": "opportunity",
    "opportunities": "opportunity",
}


def _assignees_from_entry(entry: dict[str, Any]) -> list[dict[str, Any]]:
    assignee_ids = entry.get("assignee_user_ids")
    if not isinstance(assignee_ids, list):
        return []
    return [
        {"user_id": user_id, "name": eval_actor_name() if user_id == eval_actor_subject() else user_id}
        for user_id in assignee_ids
        if isinstance(user_id, str)
    ]


def _record_from_entry(entry: dict[str, Any]) -> dict[str, str] | None:
    record_uuid = entry.get("record_uuid")
    if not isinstance(record_uuid, str):
        return None
    payload: dict[str, str] = {"uuid": record_uuid}
    record_type = entry.get("record_type")
    if isinstance(record_type, str):
        payload["type"] = _TASK_RECORD_TYPES[record_type.lower()]
    record_name = entry.get("record_name")
    if isinstance(record_name, str) and record_name:
        payload["name"] = record_name
    return payload


def _task_row_from_entry(task_id: str, entry: dict[str, Any]) -> dict[str, Any]:
    """A fixture task as a ``search_tasks`` / ``get_task`` row."""
    row: dict[str, Any] = {"task_uuid": task_id, "name": entry.get("name", "Task")}
    _overlay_task_fields(row, entry)
    return row


def _overlay_task_fields(row: dict[str, Any], entry: dict[str, Any]) -> None:
    if name := entry.get("name"):
        row["name"] = name
    if "description" in entry:
        row["description"] = entry["description"]
    if "dueAt" in entry:
        if entry["dueAt"]:
            row["due_date"] = str(entry["dueAt"])[:10]
        else:
            row.pop("due_date", None)
    completed_at = entry.get("completedAt")
    if entry.get("status") == "completed" or completed_at:
        row["status"] = "completed"
        if completed_at:
            row["completed_at"] = completed_at
    else:
        row["status"] = "open"
        row.pop("completed_at", None)
    row["priority"] = entry.get("priority") or row.get("priority") or "medium"
    if "assignee_user_ids" in entry:
        row["assignees"] = _assignees_from_entry(entry)
    else:
        row.setdefault("assignees", [])
    if "record_uuid" in entry:
        if entry["record_uuid"] is None:
            row.pop("record", None)
        elif record := _record_from_entry(entry):
            existing_record = row.get("record")
            if isinstance(existing_record, dict) and existing_record.get("uuid") == record["uuid"]:
                existing_record.update(record)
            else:
                row["record"] = record
    if "meeting_uuid" in entry:
        if entry["meeting_uuid"] is None:
            row.pop("due_meeting", None)
        else:
            row["due_meeting"] = {"meeting_uuid": entry["meeting_uuid"]}


def _task_argument_mismatch(tool_name: str, arguments: dict[str, Any], message: str) -> NoReturn:
    raise EvalEnvironmentDispatchError(
        message,
        tool_name=tool_name,
        error_type="EVAL_ENVIRONMENT_ARGUMENT_MISMATCH",
        details={"actual_arguments": arguments},
    )


def _task_items(tool_name: str, arguments: dict[str, Any], key: str) -> list[dict[str, Any]]:
    items = arguments.get(key)
    if not isinstance(items, list) or not items or not all(isinstance(item, dict) for item in items):
        _task_argument_mismatch(tool_name, arguments, f"{key} must be a non-empty list of objects")
    return items


def _task_lookup_arguments(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """A single-task ``create_tasks`` call matches create templates by that task's own fields."""
    items = arguments.get("tasks")
    if tool_name == "create_tasks" and isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict):
        return dict(items[0])
    return arguments


def _new_task_fields(tool_name: str, arguments: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    """Map one ``create_tasks`` item to fixture task state."""
    if item.get("kind") == "follow_up" and not item.get("meeting_uuid"):
        _task_argument_mismatch(tool_name, arguments, "kind=follow_up needs meeting_uuid")
    if item.get("meeting_uuid") and item.get("kind", "task") == "task" and item.get("due_date"):
        _task_argument_mismatch(tool_name, arguments, "a task is due on due_date or at meeting_uuid, not both")
    fields: dict[str, Any] = {"status": "open", "priority": item.get("priority", "medium")}
    for source, target in (("name", "name"), ("description", "description"), ("due_date", "dueAt")):
        if isinstance(value := item.get(source), str) and value.strip():
            fields[target] = value
    if item.get("priority") in ("high", "medium", "low"):
        fields["priority"] = item["priority"]
    assignees = item.get("assignee_user_ids")
    fields["assignee_user_ids"] = (
        [user for user in assignees if isinstance(user, str) and user]
        if isinstance(assignees, list)
        else [eval_actor_subject()]
    )
    if isinstance(record_uuid := item.get("record_uuid"), str) and record_uuid.strip():
        fields["record_uuid"] = record_uuid
    if isinstance(meeting_uuid := item.get("meeting_uuid"), str) and meeting_uuid.strip():
        fields["meeting_uuid"] = meeting_uuid
    return fields


def _task_update_fields(
    tool_name: str, arguments: dict[str, Any], item: dict[str, Any], entry: dict[str, Any]
) -> dict[str, Any]:
    """Map one ``update_tasks`` item onto a fixture task's current state."""
    if sum(bool(item.get(key)) for key in ("due_date", "due_meeting_uuid", "clear_due")) > 1:
        _task_argument_mismatch(tool_name, arguments, "set one of due_date, due_meeting_uuid or clear_due")
    if item.get("record_uuid") and item.get("clear_record"):
        _task_argument_mismatch(tool_name, arguments, "record_uuid and clear_record conflict")
    fields: dict[str, Any] = {}
    if isinstance(item.get("completed"), bool):
        fields["status"] = "completed" if item["completed"] else "open"
        fields["completedAt"] = entry.get("completion_at") if item["completed"] else None
    for source, target in (("name", "name"), ("description", "description"), ("due_date", "dueAt")):
        if isinstance(value := item.get(source), str) and value.strip():
            fields[target] = value
    if item.get("priority") in ("high", "medium", "low"):
        fields["priority"] = item["priority"]
    if isinstance(meeting_uuid := item.get("due_meeting_uuid"), str) and meeting_uuid.strip():
        fields["meeting_uuid"] = meeting_uuid
        fields["dueAt"] = None
    if item.get("clear_due") is True:
        fields["dueAt"] = None
        fields["meeting_uuid"] = None
    add = [user for user in item.get("add_assignee_user_ids") or [] if isinstance(user, str)]
    remove = {user for user in item.get("remove_assignee_user_ids") or [] if isinstance(user, str)}
    if add or remove:
        current = [user for user in entry.get("assignee_user_ids") or [] if user not in remove]
        fields["assignee_user_ids"] = current + [user for user in add if user not in current]
    if isinstance(record_uuid := item.get("record_uuid"), str) and record_uuid.strip():
        fields["record_uuid"] = record_uuid
        fields["record_name"] = None
    if item.get("clear_record") is True:
        fields["record_uuid"] = None
    return fields


_RECORD_OBJECT_TYPES = frozenset({"accounts", "contacts", "opportunities"})


def _apply_record_write_echo(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    result: Any,
    data_updates: dict[str, Any],
    initial_state: dict[str, Any],
) -> tuple[Any, dict[str, Any]]:
    """Echo an update_records call: one result per submitted record, and its fields written to session state."""
    if tool_name != "update_records" or not isinstance(result, dict):
        return result, data_updates
    object_type = arguments.get("object_type")
    updates = arguments.get("updates")
    records = initial_state.get(object_type) if isinstance(object_type, str) else None
    if object_type not in _RECORD_OBJECT_TYPES or not isinstance(records, dict) or not isinstance(updates, list):
        raise EvalEnvironmentDispatchError(
            "update_records needs an object_type and a list of updates.",
            tool_name=tool_name,
            error_type="EVAL_ENVIRONMENT_ARGUMENT_MISMATCH",
            details={"actual_arguments": arguments},
        )
    echoed = copy.deepcopy(result)
    updated_data = copy.deepcopy(data_updates)
    bucket = updated_data.setdefault(object_type, {})
    results = []
    for index, update in enumerate(updates):
        record_id = update.get("record_id") if isinstance(update, dict) else None
        fields = update.get("fields") if isinstance(update, dict) else None
        key = resolve_eval_record_key(record_id, records=records) if isinstance(record_id, str) else None
        if key is None or not isinstance(fields, dict):
            raise EvalEnvironmentDispatchError(
                f"No {object_type} record has id {record_id!r}.",
                tool_name=tool_name,
                error_type="NOT_FOUND",
            )
        bucket.setdefault(key, {}).update(fields)
        results.append(
            {
                "index": index,
                "ok": True,
                "persisted": True,
                "outcome_unknown": False,
                "id": record_id,
                "error": None,
                "name": records[key]["name"],
                "fields": fields,
            }
        )
    echoed["results"] = results
    return echoed, updated_data


_MEETING_TIME_ECHO = {"name": "name", "start": "startDateTime", "end": "endDateTime"}
_MEETING_UPDATE_FIELDS = (
    "name",
    "start",
    "end",
    "timezone",
    "description",
    "add_attendee_emails",
    "remove_attendee_emails",
)


def _apply_meeting_write_echo(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    result: Any,
    data_updates: dict[str, Any],
) -> tuple[Any, dict[str, Any]]:
    """Echo what a calendar write submitted (title, times, invitees, notify mode, purpose), as the live tools do."""
    if not isinstance(result, dict) or tool_name not in {
        "create_meeting",
        "update_meeting",
        "cancel_meeting",
        "set_meeting_purpose",
    }:
        return result, data_updates
    echoed = copy.deepcopy(result)
    if tool_name in {"create_meeting", "update_meeting"}:
        echoed["meeting"].update(
            {key: arguments[argument] for argument, key in _MEETING_TIME_ECHO.items() if arguments.get(argument)}
        )
    if tool_name == "create_meeting":
        echoed["invited"] = list(arguments.get("attendee_emails") or [])
        echoed["purpose_set"] = arguments.get("purpose")
    if tool_name == "update_meeting":
        echoed["changed"] = [field for field in _MEETING_UPDATE_FIELDS if arguments.get(field)]
    if tool_name in {"create_meeting", "update_meeting", "cancel_meeting"}:
        echoed["notified"] = arguments.get("notify")
    if tool_name == "set_meeting_purpose":
        # The interaction's single ``updated`` row carries the canonical label; each submitted meeting gets one.
        (updated,) = echoed["updated"]
        echoed["updated"] = [{**updated, "uuid": meeting_uuid} for meeting_uuid in arguments.get("meeting_uuids") or []]
    return echoed, data_updates


def _apply_task_write_echo(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    result: Any,
    state_updates: dict[str, Any],
    entries: dict[str, dict[str, Any]],
) -> tuple[Any, dict[str, Any]]:
    """Build task write results from the submitted items and record them in session state.

    ``create_tasks`` fixtures supply the created rows (the uuids); ``update_tasks`` and ``delete_tasks`` results are
    built from the session's current tasks, matching the live tools' result shapes.
    """
    if tool_name not in {"create_tasks", "update_tasks", "delete_tasks"} or not isinstance(result, dict):
        return result, state_updates
    echoed = copy.deepcopy(result)
    echoed_state = copy.deepcopy(state_updates)
    tasks_state = echoed_state.setdefault("tasks", {})

    if tool_name == "create_tasks":
        items = _task_items(tool_name, arguments, "tasks")
        created = echoed.get("created")
        if not isinstance(created, list) or len(created) < len(items):
            _task_argument_mismatch(tool_name, arguments, "the fixture creates fewer tasks than were requested")
        rows: list[dict[str, Any]] = []
        for item, row in zip(items, created, strict=False):
            task_id = row["task_uuid"]
            if task_id in entries:
                raise EvalEnvironmentDispatchError(
                    "This fixture cannot represent another creation with the same task template; use live task tools.",
                    tool_name=tool_name,
                    error_type="EVAL_ENVIRONMENT_UNSUPPORTED_WRITE",
                )
            entry = _new_task_fields(tool_name, arguments, item)
            fixture_record = row.get("record")
            if isinstance(fixture_record, dict) and fixture_record.get("uuid") == entry.get("record_uuid"):
                entry["record_name"] = fixture_record.get("name")
                entry["record_type"] = fixture_record["type"]
            tasks_state[task_id] = entry
            rows.append(_task_row_from_entry(task_id, entry))
        echoed["created"], echoed["failed"] = rows, []
        return echoed, echoed_state

    if tool_name == "update_tasks":
        updated: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for item in _task_items(tool_name, arguments, "updates"):
            task_id = item.get("task_uuid")
            entry = entries.get(task_id) if isinstance(task_id, str) else None
            if not isinstance(task_id, str) or entry is None:
                failed.append({"task_uuid": task_id, "error_type": "TASK_NOT_FOUND"})
                continue
            fields = _task_update_fields(tool_name, arguments, item, entry)
            merged = {**entry, **fields}
            tasks_state[task_id] = {**(tasks_state.get(task_id) or {}), **fields}
            changed = sorted(
                {_TASK_CHANGED[key] for key in fields if key in _TASK_CHANGED}
                | ({"comment"} if item.get("comment") else set())
            )
            updated.append(
                {
                    "task_uuid": task_id,
                    "name": merged.get("name", "Task"),
                    "changed": changed,
                    "still_visible": True,
                    "task": _task_row_from_entry(task_id, merged),
                }
            )
        echoed.update({"updated": updated, "unchanged": [], "failed": failed})
        return echoed, echoed_state

    task_ids = arguments.get("task_uuids")
    if not isinstance(task_ids, list) or not task_ids:
        _task_argument_mismatch(tool_name, arguments, "task_uuids must be a non-empty list")
    deleted = [
        {"task_uuid": task_id, "name": entries[task_id].get("name", "Task")}
        for task_id in task_ids
        if task_id in entries
    ]
    echoed.update(
        {
            "deleted": deleted,
            "failed": [{"task_uuid": t, "error_type": "TASK_NOT_FOUND"} for t in task_ids if t not in entries],
        }
    )
    deleted_ids = echoed_state.setdefault("_deleted_tasks", [])
    deleted_ids.extend(item["task_uuid"] for item in deleted)
    return echoed, echoed_state


_TASK_CHANGED = {
    "status": "completed",
    "name": "name",
    "description": "description",
    "dueAt": "due",
    "meeting_uuid": "due",
    "priority": "priority",
    "assignee_user_ids": "assignees",
    "record_uuid": "record",
}


def _apply_task_state_to_result(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    result: Any,
    state_updates: dict[str, Any],
    initial_state: dict[str, Any],
) -> Any:
    """Serve ``get_task`` / ``search_tasks`` from the session's current tasks, in the live result shapes."""
    if tool_name not in {"get_task", "search_tasks"} or not isinstance(result, dict):
        return result
    entries = _effective_task_entries(state_updates, initial_state)
    merged = copy.deepcopy(result)

    if tool_name == "get_task":
        task_ids = [task_id for task_id in arguments.get("task_uuids") or [] if isinstance(task_id, str)]
        merged["tasks"] = [
            _task_row_from_entry(task_id, entries[task_id]) for task_id in task_ids if task_id in entries
        ]
        merged["not_found"] = [task_id for task_id in task_ids if task_id not in entries]
        return merged

    status = arguments.get("status") or "open"
    rows = [_task_row_from_entry(task_id, entry) for task_id, entry in entries.items()]
    if status in ("open", "completed"):
        rows = [row for row in rows if row["status"] == status]
    limit = arguments.get("limit")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        limit = 25
    merged.update({"total": len(rows), "returned": min(len(rows), limit), "next_cursor": None, "tasks": rows[:limit]})
    return merged


def lookup_arguments(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return _task_lookup_arguments(tool_name, arguments)


def lookup_fallback(tool_name: str, arguments: dict[str, Any]) -> EvalEnvironmentInteractionOutcome | None:
    if tool_name == "get_account_information" and _has_explicit_entity_lookup(arguments):
        return EvalEnvironmentInteractionOutcome(result={"account": None, "key_contacts": [], "found": False})
    return None


def simulate_interaction(request: EvalEnvironmentInteractionRequest) -> EvalEnvironmentInteractionOutcome | None:
    if request.matched_access == "write" and not request.matched_state_updates:
        return None
    arguments = dict(request.arguments)
    state = dict(request.session_state)
    initial = dict(request.initial_state)
    if request.matched_access is None:
        if request.tool_name != "get_task":
            return None
        result = _apply_task_state_to_result(
            tool_name=request.tool_name, arguments=arguments, result={}, state_updates=state, initial_state=initial
        )
        return EvalEnvironmentInteractionOutcome(result=result)
    result, updates = _apply_task_write_echo(
        tool_name=request.tool_name,
        arguments=arguments,
        result=request.matched_result,
        state_updates=dict(request.matched_state_updates),
        entries=_effective_task_entries(state, initial),
    )
    result, updates = _apply_meeting_write_echo(
        tool_name=request.tool_name, arguments=arguments, result=result, data_updates=updates
    )
    result, updates = _apply_record_write_echo(
        tool_name=request.tool_name, arguments=arguments, result=result, data_updates=updates, initial_state=initial
    )
    return EvalEnvironmentInteractionOutcome(
        result=_apply_task_state_to_result(
            tool_name=request.tool_name, arguments=arguments, result=result, state_updates=state, initial_state=initial
        ),
        state_updates=updates,
    )
