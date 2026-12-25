#!/usr/bin/env python3
"""Validate or reconcile AgentFlow-owned Datadog monitors for one deployment."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import contextlib
import json
import os
from typing import Any

import httpx

from agentflow_core.observability.datadog_monitors import (
    ALERT_ROUTE_ENV_VAR,
    GUARDRAIL_ROUTE_ENV_VAR,
    MANAGED_TAG,
    MonitorDefinition,
    MonitorTarget,
    background_maintenance_monitors,
    guardrail_monitors,
)
from agentflow_core.security.redaction import redact_text

DEFAULT_TIMEOUT_SECONDS = 30.0
SEARCH_PAGE_SIZE = 100
MAX_SEARCH_PAGES = 10
DATADOG_SITES = frozenset(
    {
        "datadoghq.com",
        "us3.datadoghq.com",
        "us5.datadoghq.com",
        "datadoghq.eu",
        "ap1.datadoghq.com",
        "ap2.datadoghq.com",
        "uk1.datadoghq.com",
        "ddog-gov.com",
        "us2.ddog-gov.com",
    }
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Render locally without contacting Datadog (default).")
    mode.add_argument("--validate-only", action="store_true", help="Ask Datadog to validate every rendered monitor.")
    mode.add_argument("--apply", action="store_true", help="Validate, then create or update every rendered monitor.")
    parser.add_argument("--family", choices=("background", "guardrails"), default="background")
    parser.add_argument("--deployment", required=True, help="Stable installation name used in monitor IDs and tags.")
    parser.add_argument("--env", required=True, dest="environment", help="Exact Datadog env tag emitted by AgentFlow.")
    parser.add_argument("--service", required=True, help="Exact Datadog service tag emitted by the monitored process.")
    parser.add_argument(
        "--telemetry-verified",
        action="store_true",
        help="Confirm the target emits the metrics and tags listed in the runbook (required for network modes).",
    )
    return parser


def _base_url(site: str) -> str:
    value = site.strip()
    if value not in DATADOG_SITES:
        raise ValueError(f"DATADOG_SITE must be one of: {', '.join(sorted(DATADOG_SITES))}")
    return f"https://api.{value}"


def _client(environment: Mapping[str, str]) -> httpx.Client:
    api_key = environment.get("DATADOG_API_KEY")
    app_key = environment.get("DATADOG_APP_KEY") or environment.get("DATADOG_APPLICATION_KEY")
    if not api_key:
        raise ValueError("DATADOG_API_KEY is required")
    if not app_key:
        raise ValueError("DATADOG_APP_KEY or DATADOG_APPLICATION_KEY is required")
    return httpx.Client(
        base_url=_base_url(environment.get("DATADOG_SITE", "datadoghq.com")),
        headers={"DD-API-KEY": api_key, "DD-APPLICATION-KEY": app_key},
        timeout=DEFAULT_TIMEOUT_SECONDS,
    )


def _target_search_query(target: MonitorTarget, family: str) -> str:
    return (
        f"tag:{MANAGED_TAG} tag:service:agentflow-{family} tag:deployment:{target.deployment} "
        f"tag:env:{target.environment} tag:target_service:{target.service}"
    )


def _managed_id(tags: Sequence[str]) -> str | None:
    values = [tag.removeprefix("monitor_id:") for tag in tags if tag.startswith("monitor_id:")]
    return values[0] if len(values) == 1 else None


def _load_managed_monitors(client: httpx.Client, target: MonitorTarget, family: str) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for page in range(MAX_SEARCH_PAGES):
        response = client.get(
            "/api/v1/monitor/search",
            params={"query": _target_search_query(target, family), "page": page, "per_page": SEARCH_PAGE_SIZE},
        )
        response.raise_for_status()
        monitors = response.json().get("monitors", [])
        for monitor in monitors:
            identifier = _managed_id(monitor.get("tags", []))
            if identifier is not None:
                if identifier in result:
                    raise ValueError(
                        f"multiple Datadog monitors use managed ID {identifier}; resolve the collision first"
                    )
                result[identifier] = monitor
        if len(monitors) < SEARCH_PAGE_SIZE:
            return result
    raise ValueError(
        f"more than {SEARCH_PAGE_SIZE * MAX_SEARCH_PAGES} managed monitors matched this target; narrow the target "
        "or remove stale definitions before applying"
    )


def _matches_payload(current: Mapping[str, Any], expected: Mapping[str, object]) -> bool:
    for field in ("name", "type", "query", "message", "priority"):
        if current.get(field) != expected[field]:
            return False
    if set(current.get("tags", [])) != set(expected["tags"]):
        return False
    current_options = current.get("options", {})
    expected_options = expected["options"]
    return (
        isinstance(current_options, Mapping)
        and isinstance(expected_options, Mapping)
        and all(current_options.get(key) == value for key, value in expected_options.items())
    )


def _validate(client: httpx.Client, definitions: Sequence[MonitorDefinition]) -> None:
    for definition in definitions:
        response = client.post("/api/v1/monitor/validate", json=definition.datadog_payload())
        response.raise_for_status()
        print(f"validated {definition.name}")


def _apply(client: httpx.Client, target: MonitorTarget, definitions: Sequence[MonitorDefinition], family: str) -> None:
    existing = _load_managed_monitors(client, target, family)
    expected_ids = {definition.managed_id for definition in definitions}
    for definition in definitions:
        payload = definition.datadog_payload()
        current = existing.get(definition.managed_id)
        if current is None:
            response = client.post("/api/v1/monitor", json=payload)
            response.raise_for_status()
            print(f"created {response.json().get('id')} {definition.name}")
        else:
            detail = client.get(f"/api/v1/monitor/{current['id']}")
            detail.raise_for_status()
            if _matches_payload(detail.json(), payload):
                print(f"unchanged {current['id']} {definition.name}")
            else:
                response = client.put(f"/api/v1/monitor/{current['id']}", json=payload)
                response.raise_for_status()
                print(f"updated {current['id']} {definition.name}")

    for identifier, monitor in sorted(existing.items()):
        if identifier not in expected_ids:
            print(
                f"stale managed monitor {monitor['id']} ({monitor['name']}); "
                "review and delete it explicitly if it is obsolete"
            )


def run(
    argv: Sequence[str] | None = None,
    *,
    environment: Mapping[str, str] | None = None,
    client: httpx.Client | None = None,
) -> int:
    args = _parser().parse_args(argv)
    env = os.environ if environment is None else environment
    network_mode = args.validate_only or args.apply
    if network_mode and not args.telemetry_verified:
        raise ValueError(
            "--telemetry-verified is required for network modes; verify the runbook metrics and tags first"
        )

    render, route_key = (
        (guardrail_monitors, GUARDRAIL_ROUTE_ENV_VAR)
        if args.family == "guardrails"
        else (background_maintenance_monitors, ALERT_ROUTE_ENV_VAR)
    )
    route = env.get(route_key, "")
    if not network_mode and not route:
        route = "@example-agentflow-alerts"
    target = MonitorTarget(args.deployment, args.environment, args.service)
    definitions = render(target, alert_route=route)

    if not network_mode:
        for definition in definitions:
            payload = definition.datadog_payload()
            print(definition.name)
            print(f"  query: {payload['query']}")
            print(f"  tags: {','.join(payload['tags'])}")
        print("\nDry run only. Use --validate-only or --apply for network modes.")
        return 0

    owned_client = client is None
    active_client = client or _client(env)
    try:
        _validate(active_client, definitions)
        if args.apply:
            _apply(active_client, target, definitions, args.family)
    finally:
        if owned_client:
            active_client.close()
    return 0


def main() -> int:
    try:
        return run()
    except (ValueError, httpx.HTTPError) as exc:
        print(f"Failed to manage AgentFlow Datadog monitors: {exc}")
        if isinstance(exc, httpx.HTTPStatusError):
            details: str | None = None
            with contextlib.suppress(json.JSONDecodeError):
                details = redact_text(json.dumps(exc.response.json(), sort_keys=True))
            if details is None:
                details = redact_text(exc.response.text[:2000])
            if details:
                print(details)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
