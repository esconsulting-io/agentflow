#!/usr/bin/env python3
"""Remove implementation-only wording from the published OpenAPI descriptions."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from public_operation_policy import public_spec

ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = ROOT / "openapi.json"

OPERATION_DESCRIPTIONS = {
    ("GET", "/api/v1/agents/{id}/guardrails"): (
        "Return the tenant guardrail catalog with an `assigned` flag for the selected agent."
    ),
    ("GET", "/api/v1/artifacts/types"): (
        "Return lightweight artifact type specifications used to render runtime artifact instances."
    ),
    ("GET", "/api/v1/artifact-types/schemas"): (
        "Return JSON Schema describing each artifact type's content and declared events.\n\n"
        "Types that declare neither a ``content_schema`` nor an ``EventAction(summary_schema=...)`` are omitted. "
        "Clients can consume this response to generate types or validate outgoing event payloads before posting "
        "to ``/artifacts/{id}/action``."
    ),
    ("PATCH", "/api/v1/artifacts/{artifact_id}/state"): (
        "Update an artifact's state.\n\n"
        "This endpoint records lifecycle changes after a user or tool interacts with an artifact. "
        "The state is merged with the existing state.\n\n"
        "Example state updates:\n"
        '- Approved: {"status": "approved", "approved_at": "2026-01-24T10:30:00Z"}\n'
        '- Complete: {"status": "complete", "completed_at": "2026-01-24T10:30:00Z"}\n'
        '- Cancelled: {"status": "cancelled", "cancelled_at": "2026-01-24T10:30:00Z"}'
    ),
    ("POST", "/api/v1/artifacts/{artifact_id}/action"): (
        "Record a user action against a multi-event artifact.\n\n"
        "For a terminal lifecycle change, the state route is sufficient. This endpoint supports artifacts whose "
        "users produce multiple declared events over time; each event carries a client-generated ``eventId`` so "
        "it is independently addressable and re-delivery is idempotent.\n\n"
        "``actionName`` must be declared as an event action for the artifact type. State actions belong in "
        "``PATCH /state`` so the artifact state and replay ledger update atomically. ``summary`` is serialized "
        "into the ``<artifact_action>`` body the agent sees on the next turn."
    ),
    ("POST", "/api/v1/agent/{id}/context/blocks/build"): (
        "Build session context blocks for an agent.\n\n"
        "Requires authentication so context blocks can access assigned resources, memory, and other "
        "tenant-scoped data via the bearer token."
    ),
    ("POST", "/api/v1/agent/context/preload"): (
        "Preload cacheable dynamic blocks for the current user.\n\n"
        "A client can call this when the chat page opens so eligible assigned context is cached before the first message."
    ),
    ("POST", "/api/v1/agent/{id}/prewarm"): (
        "Asynchronously warm the selected agent's stable provider prompt prefix. The endpoint returns `202` after "
        "validating the agent, model, and assembled prefix; the warm-up result is not part of a conversation."
    ),
    ("GET", "/api/v1/knowledge-bases/templates"): ("List the knowledge-base recipes available to the current tenant."),
    ("GET", "/api/v1/prompt-blocks"): (
        "List system-managed and tenant-managed prompt blocks available to the current tenant."
    ),
    ("POST", "/api/v1/prompt-blocks"): (
        "Create a tenant-managed static prompt block or a tenant override for a system-managed static block."
    ),
    ("DELETE", "/api/v1/prompt-blocks/{name}"): ("Delete a tenant-managed static block or remove its tenant override."),
    ("GET", "/api/v1/agent/{id}/subagents"): (
        "List the system-managed and tenant-created sub-agents available to the selected parent agent."
    ),
    ("PATCH", "/api/v1/agent/{id}/subagents/{subagent_id}"): (
        "Update a tenant-created sub-agent, or update the allowed tenant-owned assignments on a system-managed sub-agent."
    ),
    ("GET", "/api/v1/admin/usage/enforcement-reconciliation"): (
        "Return the current month's recorded, pending, reserved, and capped usage totals used for tenant-admin budget reconciliation."
    ),
    ("GET", "/api/v1/admin/usage/summary"): (
        "Return the authenticated tenant's durable usage totals and monthly cap settings."
    ),
    ("GET", "/api/calls/lookup/by-phone"): "Return the most recent voice call for a phone number.",
    ("GET", "/api/v1/calls/lookup/by-phone"): "Return the most recent voice call for a phone number.",
    ("GET", "/api/calls/{vapi_call_id}"): "Return the current state of a voice call.",
    ("GET", "/api/v1/calls/{vapi_call_id}"): "Return the current state of a voice call.",
    ("GET", "/health"): "Return a constant liveness response while the API process is running.",
    ("GET", "/ready"): (
        "Return `200` only when application initialization is complete and the tenant data store is reachable."
    ),
    ("DELETE", "/api/v1/agent/{id}"): (
        "Delete an agent from the database.\n\n"
        "This permanently removes the agent and invalidates cached instances. System agents are protected and cannot be deleted."
    ),
}

OPERATION_SUMMARIES = {
    ("GET", "/ready"): "Readiness Probe",
}

REPLACEMENTS = {
    "the SPA's": "the client application's",
    "the SPA": "the client application",
    "SPA": "client application",
    "frontend": "client",
    "Frontends": "Clients",
    "Frontend": "Client",
    "DB-backed": "tenant-managed",
    "database-backed": "tenant-managed",
    "code-managed": "system-managed",
    "tenant DB": "tenant data store",
    "magazine_html": "html_export",
    "records_table_csv": "table_csv",
    "records_table_xlsx": "table_xlsx",
    "warehouse_query_result_csv": "data_csv",
    "warehouse_query_result_xlsx": "data_xlsx",
    "email\nbodies": "message\nbodies",
    "a Syncly data object": "a provider data object",
}


def _sanitize(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _sanitize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, str):
        for old, new in REPLACEMENTS.items():
            value = value.replace(old, new)
    return value


def main() -> None:
    spec = _sanitize(public_spec(json.loads(SPEC_PATH.read_text())))
    operation_count = 0
    filled_count = 0
    for path_item in spec["paths"].values():
        for method in ("get", "post", "put", "patch", "delete"):
            operation = path_item.get(method)
            if operation is None:
                continue
            operation_count += 1
            if not operation.get("description"):
                summary = operation["summary"]
                operation["description"] = f"Use this endpoint to {summary[0].lower() + summary[1:]}."
                filled_count += 1
    for (method, path), description in OPERATION_DESCRIPTIONS.items():
        spec["paths"][path][method.lower()]["description"] = description
    for (method, path), summary in OPERATION_SUMMARIES.items():
        spec["paths"][path][method.lower()]["summary"] = summary
    SPEC_PATH.write_text(json.dumps(spec, indent=2) + "\n")
    print(
        f"sanitized {len(OPERATION_DESCRIPTIONS)} operation descriptions, filled {filled_count} of "
        f"{operation_count} public operations, and normalized public schema wording"
    )


if __name__ == "__main__":
    main()
