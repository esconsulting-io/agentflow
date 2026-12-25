from __future__ import annotations

import json

import httpx
import pytest

from agentflow_core.observability.datadog_monitors import ALERT_ROUTE_ENV_VAR, GUARDRAIL_ROUTE_ENV_VAR
from scripts import manage_datadog_monitors

ARGS = ["--deployment=customer-a", "--env=production", "--service=agentflow-worker"]
ENVIRONMENT = {ALERT_ROUTE_ENV_VAR: "@customer-a-agentflow-alerts"}


def _client(handler: httpx.MockTransport) -> httpx.Client:
    return httpx.Client(base_url="https://api.datadoghq.example", transport=handler)


def test_dry_run_needs_no_credentials_or_datadog_connection(capsys: pytest.CaptureFixture[str]) -> None:
    assert manage_datadog_monitors.run(ARGS, environment={}) == 0

    output = capsys.readouterr().out
    assert "AgentFlow maintenance budget exhausted" in output
    assert "Dry run only" in output


def test_network_modes_require_explicit_telemetry_verification() -> None:
    with pytest.raises(ValueError, match="--telemetry-verified is required"):
        manage_datadog_monitors.run(["--validate-only", *ARGS], environment=ENVIRONMENT)


def test_datadog_client_rejects_arbitrary_or_plaintext_credential_destinations() -> None:
    credentials = {"DATADOG_API_KEY": "api-key", "DATADOG_APP_KEY": "app-key"}
    for site in ("http://datadoghq.com", "https://attacker.example"):
        with pytest.raises(ValueError, match="DATADOG_SITE must be one of"):
            manage_datadog_monitors._client({**credentials, "DATADOG_SITE": site})

    with manage_datadog_monitors._client({**credentials, "DATADOG_SITE": "datadoghq.eu"}) as client:
        assert client.base_url == httpx.URL("https://api.datadoghq.eu")


def test_validate_only_checks_every_monitor_before_any_mutation(capsys: pytest.CaptureFixture[str]) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={}, request=request)

    with _client(httpx.MockTransport(handler)) as client:
        result = manage_datadog_monitors.run(
            ["--validate-only", "--telemetry-verified", *ARGS], environment=ENVIRONMENT, client=client
        )

    assert result == 0
    assert [(request.method, request.url.path) for request in requests] == [("POST", "/api/v1/monitor/validate")] * 5
    assert capsys.readouterr().out.count("validated ") == 5


def test_failed_validation_prevents_all_monitor_writes() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(400, json={"errors": ["invalid query"]}, request=request)

    with _client(httpx.MockTransport(handler)) as client, pytest.raises(httpx.HTTPStatusError):
        manage_datadog_monitors.run(["--apply", "--telemetry-verified", *ARGS], environment=ENVIRONMENT, client=client)

    assert [(request.method, request.url.path) for request in requests] == [("POST", "/api/v1/monitor/validate")]


def test_apply_reconciles_one_target_with_bounded_io_and_reports_stale_monitors(
    capsys: pytest.CaptureFixture[str],
) -> None:
    requests: list[httpx.Request] = []
    rendered = manage_datadog_monitors.background_maintenance_monitors(
        manage_datadog_monitors.MonitorTarget("customer-a", "production", "agentflow-worker"),
        alert_route="@customer-a-agentflow-alerts",
    )
    first_id = rendered[0].managed_id

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v1/monitor/search":
            return httpx.Response(
                200,
                json={
                    "monitors": [
                        {"id": 41, "name": "existing", "tags": [f"monitor_id:{first_id}"]},
                        {"id": 42, "name": "retired", "tags": ["monitor_id:retired-definition"]},
                    ]
                },
                request=request,
            )
        if request.url.path == "/api/v1/monitor/41":
            return httpx.Response(200, json={"name": "drifted"}, request=request)
        if request.method == "POST" and request.url.path == "/api/v1/monitor":
            return httpx.Response(200, json={"id": 100 + len(requests)}, request=request)
        return httpx.Response(200, json={}, request=request)

    with _client(httpx.MockTransport(handler)) as client:
        result = manage_datadog_monitors.run(
            ["--apply", "--telemetry-verified", *ARGS], environment=ENVIRONMENT, client=client
        )

    assert result == 0
    assert [(request.method, request.url.path) for request in requests[:5]] == [
        ("POST", "/api/v1/monitor/validate")
    ] * 5
    assert requests[5].method == "GET" and requests[5].url.path == "/api/v1/monitor/search"
    assert requests[5].url.params["query"] == (
        "tag:managed_by:agentflow-core tag:service:agentflow-background tag:deployment:customer-a "
        "tag:env:production tag:target_service:agentflow-worker"
    )
    assert requests[5].url.params["page"] == "0"
    assert requests[5].url.params["per_page"] == "100"
    assert [(request.method, request.url.path) for request in requests[6:]] == [
        ("GET", "/api/v1/monitor/41"),
        ("PUT", "/api/v1/monitor/41"),
        ("POST", "/api/v1/monitor"),
        ("POST", "/api/v1/monitor"),
        ("POST", "/api/v1/monitor"),
        ("POST", "/api/v1/monitor"),
    ]
    output = capsys.readouterr().out
    assert "updated 41" in output
    assert "stale managed monitor 42 (retired); review and delete it explicitly" in output

    created_payload = json.loads(requests[8].content)
    assert f"monitor_id:{rendered[1].managed_id}" in created_payload["tags"]


def test_apply_refuses_ambiguous_managed_ids_before_writing() -> None:
    requests: list[httpx.Request] = []
    rendered = manage_datadog_monitors.background_maintenance_monitors(
        manage_datadog_monitors.MonitorTarget("customer-a", "production", "agentflow-worker"),
        alert_route="@customer-a-agentflow-alerts",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v1/monitor/search":
            duplicate = {"id": 41, "name": "duplicate", "tags": [f"monitor_id:{rendered[0].managed_id}"]}
            return httpx.Response(200, json={"monitors": [duplicate, {**duplicate, "id": 42}]}, request=request)
        return httpx.Response(200, json={}, request=request)

    with _client(httpx.MockTransport(handler)) as client, pytest.raises(ValueError, match="multiple Datadog monitors"):
        manage_datadog_monitors.run(["--apply", "--telemetry-verified", *ARGS], environment=ENVIRONMENT, client=client)

    assert len(requests) == 6
    assert all(request.url.path != "/api/v1/monitor" for request in requests)


def test_apply_reads_later_search_pages_and_leaves_matching_monitor_unchanged(
    capsys: pytest.CaptureFixture[str],
) -> None:
    requests: list[httpx.Request] = []
    rendered = manage_datadog_monitors.background_maintenance_monitors(
        manage_datadog_monitors.MonitorTarget("customer-a", "production", "agentflow-worker"),
        alert_route="@customer-a-agentflow-alerts",
    )
    expected_payload = rendered[0].datadog_payload()

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v1/monitor/search":
            if request.url.params["page"] == "0":
                page = [{"id": index, "name": f"stale-{index}", "tags": []} for index in range(100)]
                return httpx.Response(200, json={"monitors": page}, request=request)
            return httpx.Response(
                200,
                json={"monitors": [{"id": 41, "name": rendered[0].name, "tags": expected_payload["tags"]}]},
                request=request,
            )
        if request.url.path == "/api/v1/monitor/41":
            return httpx.Response(200, json=expected_payload, request=request)
        if request.method == "POST" and request.url.path == "/api/v1/monitor":
            return httpx.Response(200, json={"id": 101}, request=request)
        return httpx.Response(200, json={}, request=request)

    with _client(httpx.MockTransport(handler)) as client:
        manage_datadog_monitors.run(["--apply", "--telemetry-verified", *ARGS], environment=ENVIRONMENT, client=client)

    writes_to_existing = [request for request in requests if request.method == "PUT"]
    assert writes_to_existing == []
    assert [request.url.params["page"] for request in requests if request.url.path.endswith("/search")] == ["0", "1"]
    assert "unchanged 41" in capsys.readouterr().out


def test_main_handles_non_json_datadog_failure_without_exposing_secrets(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    request = httpx.Request("POST", "https://api.datadoghq.com/api/v1/monitor/validate")
    response = httpx.Response(502, text="gateway failure api_key=super-secret-value", request=request)

    def fail() -> int:
        raise httpx.HTTPStatusError("bad gateway", request=request, response=response)

    monkeypatch.setattr(manage_datadog_monitors, "run", fail)

    assert manage_datadog_monitors.main() == 1
    output = capsys.readouterr().out
    assert "gateway failure" in output
    assert "super-secret-value" not in output


def test_main_redacts_json_datadog_failure_details(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    request = httpx.Request("POST", "https://api.datadoghq.com/api/v1/monitor/validate")
    response = httpx.Response(400, json={"error": "api_key=super-secret-value"}, request=request)

    def fail() -> int:
        raise httpx.HTTPStatusError("bad request", request=request, response=response)

    monkeypatch.setattr(manage_datadog_monitors, "run", fail)

    assert manage_datadog_monitors.main() == 1
    output = capsys.readouterr().out
    assert '"error"' in output
    assert "super-secret-value" not in output


def test_guardrail_apply_uses_its_own_notification_route_and_monitor_inventory():
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"monitors": []})
        return httpx.Response(200, json={"id": 27})

    with _client(httpx.MockTransport(handle)) as client:
        manage_datadog_monitors.run(
            ["--family=guardrails", "--apply", "--telemetry-verified", *ARGS],
            environment={**ENVIRONMENT, GUARDRAIL_ROUTE_ENV_VAR: "@guardrail-ops"},
            client=client,
        )
    validation, inventory, creation = requests
    assert validation.url.path == "/api/v1/monitor/validate" and validation.content == creation.content
    assert "tag:service:agentflow-guardrails" in inventory.url.params["query"]
    assert (creation.method, creation.url.path) == ("POST", "/api/v1/monitor")
    monitor = json.loads(creation.content)
    assert "@guardrail-ops" in monitor["message"] and ENVIRONMENT[ALERT_ROUTE_ENV_VAR] not in monitor["message"]
    assert monitor["query"] == (
        "sum(last_10m):sum:agentflow.guardrails.evaluation_failed"
        "{deployment:customer-a,env:production,service:agentflow-worker} by {tenant,stage,outcome}.as_count() >= 5"
    )
