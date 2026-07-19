from typing import Any


def extract_task_rows(value: dict[str, Any]) -> list[dict[str, Any]]:
    """Return task dictionaries from the supported task-list payload shapes."""
    tasks_value = value.get("tasks")
    if isinstance(tasks_value, dict):
        raw_tasks = tasks_value.get("data")
    elif isinstance(tasks_value, list):
        raw_tasks = tasks_value
    else:
        raw_tasks = value.get("data")

    if not isinstance(raw_tasks, list):
        return []
    return [task for task in raw_tasks if isinstance(task, dict)]


def extract_task_pagination(value: dict[str, Any]) -> dict[str, Any]:
    tasks_value = value.get("tasks")
    if isinstance(tasks_value, dict) and isinstance(tasks_value.get("pagination"), dict):
        return tasks_value["pagination"]
    return {}


def extract_task_uuids(value: dict[str, Any]) -> list[str]:
    raw_uuids = value.get("taskUuids")
    if not isinstance(raw_uuids, list):
        raw_uuids = value.get("task_uuids")

    if not isinstance(raw_uuids, list):
        raw_uuids = [task.get("uuid") for task in extract_task_rows(value)]

    return [uuid.strip() for uuid in raw_uuids if isinstance(uuid, str) and uuid.strip()]


def normalize_tasks_table_payload(data: Any) -> Any:
    """Normalize cached task-list results into the live ``tasks_table`` artifact shape."""
    if not isinstance(data, dict):
        return data

    has_task_uuid_list = isinstance(data.get("taskUuids"), list) or isinstance(data.get("task_uuids"), list)
    tasks_value = data.get("tasks")
    has_task_list_container = (
        isinstance(tasks_value, list)
        or (isinstance(tasks_value, dict) and isinstance(tasks_value.get("data"), list))
        or isinstance(data.get("data"), list)
    )
    if not has_task_uuid_list and not has_task_list_container:
        return data

    raw_title = data.get("title")
    title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else "Tasks"
    return {"taskUuids": extract_task_uuids(data), "title": title}
