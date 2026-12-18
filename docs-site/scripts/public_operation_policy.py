"""Public-operation policy shared by OpenAPI audits and page generation."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

HTTP_METHODS = ("get", "post", "put", "patch", "delete")

# Goals are implemented by the backend and SDKs but intentionally deferred from
# public docs while the goal UX and terminology settle. They remain present in
# the canonical Core OpenAPI contract (contracts/openapi/agentflow.openapi.json),
# so docs audits and generators filter them out via public_spec().
DEFERRED_CORE_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/v1/conversations/{conversation_id}/goal"),
        ("GET", "/api/v1/conversations/{conversation_id}/goal/events"),
        ("PATCH", "/api/v1/conversations/{conversation_id}/goal"),
        ("POST", "/api/v1/conversations/{conversation_id}/goal"),
        ("POST", "/api/v1/conversations/{conversation_id}/goal/archive"),
        ("POST", "/api/v1/conversations/{conversation_id}/goal/cancel"),
        ("POST", "/api/v1/conversations/{conversation_id}/goal/check-now"),
        ("POST", "/api/v1/conversations/{conversation_id}/goal/pause"),
        ("POST", "/api/v1/conversations/{conversation_id}/goal/reopen"),
        ("POST", "/api/v1/conversations/{conversation_id}/goal/resume"),
    }
)

# An audited OpenAPI snapshot can come from a composed deployment with customer
# extensions. These routes are registered by customer extensions or internal
# evaluation helpers, not AgentFlow core, so they must not leak into the core
# docs or generated operation pages.
EXCLUDED_OPERATIONS: frozenset[tuple[str, str]] = DEFERRED_CORE_OPERATIONS | frozenset(
    {
        ("POST", "/api/v1/activity/timeline"),
        ("POST", "/api/v1/artifacts/{artifact_id}/automation"),
        ("POST", "/api/v1/artifacts/{artifact_id}/automation/launch"),
        ("POST", "/api/v1/artifacts/{artifact_id}/automation/pause"),
        ("POST", "/api/v1/artifacts/{artifact_id}/automation/resume"),
        ("POST", "/api/v1/artifacts/{artifact_id}/automation/run-now"),
        ("DELETE", "/api/v1/artifacts/{artifact_id}/automation"),
        ("POST", "/api/v1/artifacts/{artifact_id}/crm-change/apply"),
        ("POST", "/api/v1/artifacts/{artifact_id}/crm-batch-change/apply"),
        ("POST", "/api/v1/artifacts/{artifact_id}/custom-field/create"),
        ("POST", "/api/v1/artifacts/{artifact_id}/create-linear-issue"),
        ("POST", "/api/v1/artifacts/{artifact_id}/create-task"),
        ("POST", "/api/v1/artifacts/{artifact_id}/review/discard"),
        ("POST", "/api/v1/artifacts/{artifact_id}/schedule-meeting"),
        ("POST", "/api/v1/emails/draft"),
        ("POST", "/api/v1/emails/draft-email"),
        ("POST", "/api/v1/emails/draft-reply"),
        ("POST", "/api/v1/emails/query"),
        ("POST", "/api/v1/emails/send"),
        ("POST", "/api/v1/recommendations/generate"),
        ("POST", "/api/v1/tasks/"),
        ("GET", "/api/v1/tasks/"),
        ("GET", "/api/v1/tasks/{task_uuid}"),
        ("PATCH", "/api/v1/tasks/{task_uuid}"),
        ("POST", "/api/v1/tasks/{task_uuid}/toggle"),
        ("DELETE", "/api/v1/tasks/{task_uuid}"),
        ("POST", "/internal/evals/{id}/goal-turn"),
        ("POST", "/internal/goals/continuations/{continuation_id}/request"),
    }
)


def public_spec(spec: dict[str, Any]) -> dict[str, Any]:
    """Materialize the core-only OpenAPI contract from a composed spec."""

    result = deepcopy(spec)
    paths = result.get("paths", {})
    if not isinstance(paths, dict):
        return result

    for path, path_item in list(paths.items()):
        if not isinstance(path_item, dict):
            continue
        for method in HTTP_METHODS:
            if (method.upper(), path) in EXCLUDED_OPERATIONS:
                path_item.pop(method, None)
        if not any(method in path_item for method in HTTP_METHODS):
            paths.pop(path)

    components = result.get("components", {})
    if not isinstance(components, dict):
        return result

    references: dict[str, set[str]] = {}

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            reference = value.get("$ref")
            if isinstance(reference, str) and reference.startswith("#/components/"):
                section, _, name = reference.removeprefix("#/components/").partition("/")
                if name:
                    references.setdefault(section, set()).add(name)
            for item in value.values():
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    for path_item in paths.values():
        if not isinstance(path_item, dict):
            continue
        for method in HTTP_METHODS:
            operation = path_item.get(method)
            if not isinstance(operation, dict):
                continue
            collect(operation)
            for security in operation.get("security", []):
                if isinstance(security, dict):
                    references.setdefault("securitySchemes", set()).update(security)

    pending = [(section, name) for section, names in references.items() for name in names]
    while pending:
        section, name = pending.pop()
        value = components.get(section, {}).get(name)
        before = {key: set(names) for key, names in references.items()}
        collect(value)
        for next_section, names in references.items():
            for next_name in names - before.get(next_section, set()):
                pending.append((next_section, next_name))

    result["components"] = {
        section: {name: value for name, value in values.items() if name in references.get(section, set())}
        for section, values in components.items()
        if isinstance(values, dict) and references.get(section)
    }
    return result
