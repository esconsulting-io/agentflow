from __future__ import annotations

from pydantic import ValidationError
import pytest

from app.endpoints.shared import ToolDryRunRequest, ToolRegistrationRequest, ToolUpdateRequest
from framework.tools.sandbox.network_allowlist import validate_sandbox_network_allowlist

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "host",
    [
        "*",
        "localhost",
        "169.254.169.254",
        "10.0.0.1",
        "http://localhost",
        "internal",
    ],
)
def test_validate_sandbox_network_allowlist_rejects_ssrf_targets(host: str) -> None:
    with pytest.raises(ValueError, match="invalid host"):
        validate_sandbox_network_allowlist([host])


def test_validate_sandbox_network_allowlist_normalizes_public_hostnames() -> None:
    assert validate_sandbox_network_allowlist(["https://API.Example.COM/path"]) == ["api.example.com"]
    assert validate_sandbox_network_allowlist(["api.example.com", "API.Example.COM"]) == ["api.example.com"]


def test_validate_sandbox_network_allowlist_rejects_too_many_hosts() -> None:
    hosts = [f"host{i}.example.com" for i in range(11)]
    with pytest.raises(ValueError, match="cannot contain more than 10 entries"):
        validate_sandbox_network_allowlist(hosts)


@pytest.mark.parametrize(
    ("request_type", "payload"),
    [
        (
            ToolRegistrationRequest,
            {
                "name": "customer_echo",
                "description": "Echo",
                "function_code": "export function customer_echo() { return 1; }",
                "network_allowlist": ["*"],
            },
        ),
        (
            ToolUpdateRequest,
            {"network_allowlist": ["localhost"]},
        ),
        (
            ToolDryRunRequest,
            {
                "function_code": "export function customer_echo() { return 1; }",
                "network_allowlist": ["169.254.169.254"],
            },
        ),
    ],
)
def test_tool_request_models_reject_unsafe_network_allowlist(request_type, payload) -> None:
    with pytest.raises(ValidationError, match="invalid host"):
        request_type(**payload)


def test_tool_registration_request_accepts_safe_network_allowlist() -> None:
    request = ToolRegistrationRequest(
        name="customer_echo",
        description="Echo",
        function_code="export function customer_echo() { return 1; }",
        network_allowlist=["api.example.com"],
    )

    assert request.network_allowlist == ["api.example.com"]
