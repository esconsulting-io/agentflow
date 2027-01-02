"""Derive the read-path targets from the server's own OpenAPI document.

Every GET operation is either resolved to a concrete URL, excluded by a rule in
``routes.json``, or reported as uncovered with the reason. A route added to the
API therefore shows up in the next run without anyone editing a list.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlencode

import httpx

from benchmarks.load.cycles import SEED_UNIQUE, extract, overlay_file, render

CONFIG_PATH = Path(__file__).resolve().parent / "routes.json"
PATH_PARAM = re.compile(r"{(\w+)}")


@dataclass(frozen=True)
class Target:
    operation_id: str
    route: str
    url: str
    provider_bound: bool


@dataclass(frozen=True)
class RoutePlan:
    get_routes: int
    targets: list[Target]
    excluded: list[dict[str, str]]
    uncovered: list[dict[str, str]]


def load_config() -> dict[str, Any]:
    config = json.loads(CONFIG_PATH.read_text())
    config.setdefault("fixtures", {})
    overlay = overlay_file("routes.json")
    if overlay is not None:
        extra = json.loads(overlay.read_text())
        # Overlay rules come first so they win over the defaults for the same path.
        for key in ("exclude", "provider_bound", "path_params"):
            config[key] = [*extra.get(key, []), *config[key]]
        for key in ("query", "fixtures"):
            config[key] = {**config[key], **extra.get(key, {})}
    return config


def _first(items: list[dict[str, Any]], field: str) -> str | None:
    return str(items[0][field]) if items else None


async def discover_agent_id(client: httpx.AsyncClient, agent_name: str) -> str:
    agents = (await client.get("/api/v1/agents")).raise_for_status().json()
    for agent in agents:
        if agent["name"] == agent_name:
            return str(agent["id"])
    raise ValueError(f"Agent {agent_name!r} is absent from the benchmark tenant")


async def discover_fixtures(client: httpx.AsyncClient, *, agent_name: str, tenant: str | None) -> dict[str, str]:
    """Look up one real identifier per parameter kind from the seeded tenant."""

    async def get(path: str) -> Any:
        return (await client.get(path)).raise_for_status().json()

    agent_id = await discover_agent_id(client, agent_name)
    conversations = (await get("/api/v1/conversations?limit=1"))["conversations"]
    candidates = {
        "agent_id": agent_id,
        "agent_name": agent_name,
        "tenant": tenant,
        "today": datetime.now(UTC).date().isoformat(),
        "month_ago": (datetime.now(UTC).date() - timedelta(days=30)).isoformat(),
        "seed_unique": SEED_UNIQUE,
        "sub_agent_id": _first(await get(f"/api/v1/agents/{agent_id}/sub-agents"), "id"),
        "conversation_id": _first(conversations, "id"),
        "user_id": _first(conversations, "owner_user_id"),
        "integration_id": _first((await get("/api/v1/integrations"))["integrations"], "id"),
        "mcp_catalog_id": _first(await get("/api/v1/mcp-servers/catalog"), "catalog_id"),
        "mcp_server_id": _first(await get("/api/v1/mcp-servers"), "id"),
        "tool_id": _first(await get(f"/api/v1/agents/{agent_id}/tools"), "id"),
        "prompt_block_id": _first(await get("/api/v1/prompt-blocks"), "id"),
        "skill_id": _first(await get("/api/v1/skills"), "id"),
        "artifact_type_id": _first(await get("/api/v1/artifact-types"), "id"),
        "guardrail_id": _first(await get("/api/v1/guardrails"), "id"),
        "mention_type_id": _first(await get("/api/v1/mention-types"), "id"),
    }
    if os.getenv("DECISION_INBOX_ENABLED") == "true":
        decisions = (await get("/api/v1/decision-requests?limit=1"))["decisions"]
        candidates["decision_id"] = _first(decisions, "id")
    runs = (await get("/api/v1/evals/runs?limit=1"))["runs"]
    if runs:
        candidates["run_id"] = runs[0]["id"]
        candidates["question_set_id"] = runs[0]["question_set_ids"][0]
    # Overlay fixtures: {"name": {"path": "/api/v1/things", "items": "things", "field": "id"}}.
    for name, lookup in load_config()["fixtures"].items():
        payload = await get(lookup["path"])
        candidates[name] = _first(
            extract(payload, lookup["items"]) if lookup.get("items") else payload, lookup["field"]
        )
    return {name: value for name, value in candidates.items() if value is not None}


def plan_routes(openapi: dict[str, Any], fixtures: dict[str, str], *, include_provider_bound: bool) -> RoutePlan:
    config = load_config()
    targets: list[Target] = []
    excluded: list[dict[str, str]] = []
    uncovered: list[dict[str, str]] = []
    get_routes = 0

    for path, operations in sorted(openapi["paths"].items()):
        operation = operations.get("get")
        if operation is None:
            continue
        get_routes += 1
        route = f"GET {path}"

        exclusion = next((rule for rule in config["exclude"] if re.search(rule["pattern"], path)), None)
        if exclusion is not None:
            excluded.append({"route": route, "reason": exclusion["reason"]})
            continue
        provider_bound = any(re.search(pattern, path) for pattern in config["provider_bound"])
        if provider_bound and not include_provider_bound:
            excluded.append({"route": route, "reason": "Calls provider APIs; pass --include-provider-bound"})
            continue

        values: dict[str, str] = {}
        missing = None
        for param in PATH_PARAM.findall(path):
            rule = next(
                (
                    rule
                    for rule in config["path_params"]
                    if rule["param"] == param and re.search(rule["pattern"], path) and rule["fixture"] in fixtures
                ),
                None,
            )
            if rule is None:
                missing = param
                break
            values[param] = fixtures[rule["fixture"]]
        if missing is not None:
            uncovered.append({"route": route, "reason": f"No seeded fixture for {{{missing}}}"})
            continue

        query_template = config["query"].get(path, {})
        unfilled = next(
            (name for value in query_template.values() for name in PATH_PARAM.findall(value) if name not in fixtures),
            None,
        )
        if unfilled is not None:
            uncovered.append({"route": route, "reason": f"No seeded fixture for {{{unfilled}}}"})
            continue
        query = render(query_template, fixtures)
        required = [
            parameter["name"]
            for parameter in operation.get("parameters", [])
            if parameter["in"] == "query" and parameter.get("required") and parameter["name"] not in query
        ]
        if required:
            uncovered.append({"route": route, "reason": f"No value for required query parameter {required[0]}"})
            continue

        url = path
        for param, value in values.items():
            url = url.replace(f"{{{param}}}", value)
        if query:
            url = f"{url}?{urlencode(query)}"
        targets.append(
            Target(operation_id=operation["operationId"], route=route, url=url, provider_bound=provider_bound)
        )
    return RoutePlan(get_routes=get_routes, targets=targets, excluded=excluded, uncovered=uncovered)
