from __future__ import annotations

from pydantic import ValidationError
import pytest

from agentflow_core.app.endpoints.tools import ToolCreateRequest, ToolUpdateRequest
from agentflow_core.tools.sandbox.network_allowlist import validate_sandbox_network_allowlist


@pytest.mark.parametrize(
    "host",
    [
        "*",
        "localhost",
        "169.254.169.254",
        "10.0.0.1",
        "internal",
        "api.example.com.",
        "-api.example.com",
    ],
)
def test_validate_sandbox_network_allowlist_rejects_ssrf_targets(host: str) -> None:
    with pytest.raises(ValueError, match="invalid host"):
        validate_sandbox_network_allowlist([host])


@pytest.mark.parametrize(
    "host", ["https://api.example.com", "http://localhost", "api.example.com/v1", "api.example.com:8443"]
)
def test_validate_sandbox_network_allowlist_rejects_urls_instead_of_normalizing_them(host: str) -> None:
    with pytest.raises(ValueError, match="must be hostnames, not URLs"):
        validate_sandbox_network_allowlist([host])


def test_validate_sandbox_network_allowlist_accepts_digit_leading_punycode_and_internal_names() -> None:
    hosts = ["1password.com", "example.xn--p1ai", "metadata.google.internal", "printer.local"]
    assert validate_sandbox_network_allowlist(hosts) == hosts


def test_validate_sandbox_network_allowlist_lowercases_and_counts_hosts_after_deduplication() -> None:
    assert validate_sandbox_network_allowlist(["api.example.com", "API.Example.COM"]) == ["api.example.com"]
    assert validate_sandbox_network_allowlist(["api.example.com"] * 11) == ["api.example.com"]


def test_validate_sandbox_network_allowlist_rejects_too_many_hosts() -> None:
    hosts = [f"host{i}.example.com" for i in range(11)]
    with pytest.raises(ValueError, match="cannot contain more than 10 entries"):
        validate_sandbox_network_allowlist(hosts)


@pytest.mark.parametrize(
    ("request_type", "payload"),
    [
        (
            ToolCreateRequest,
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
    ],
)
def test_tool_request_models_reject_unsafe_network_allowlist(request_type, payload) -> None:
    with pytest.raises(ValidationError, match="invalid host"):
        request_type(**payload)


def test_tool_create_request_accepts_safe_network_allowlist() -> None:
    request = ToolCreateRequest(
        name="customer_echo",
        description="Echo",
        function_code="export function customer_echo() { return 1; }",
        network_allowlist=["api.example.com"],
    )

    assert request.network_allowlist == ["api.example.com"]
