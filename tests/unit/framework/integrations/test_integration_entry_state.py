"""Characterization of the per-entry integration state used by ``resolve_integration_states``."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from agentflow_core.integrations import states
from agentflow_core.provider_catalog.directory import DirectoryEntry

_SERVER = DirectoryEntry(
    entry_id="mcp:server-1",
    family="mcp",
    display_name="Server",
    summary="",
    topic="",
    keywords=(),
    icon="keyword-tag",
    logo_url=None,
    owner="user",
    capabilities=(),
    capability_labels=(),
    provider_id=None,
    server_id="server-1",
    service=None,
    catalog_id=None,
    auth_type="oauth",
)
_CONNECTION = replace(_SERVER, entry_id="conn:acme", family="connection", provider_id="acme", server_id=None)


def _state(entry: DirectoryEntry, **overrides: Any) -> tuple[str, str | None, tuple[str, ...]]:
    kwargs: dict[str, Any] = {
        "requirements": {},
        "connections": {},
        "assigned_servers": {"server-1"},
        "pending_imports": set(),
        "credentials": {},
        "failure": None,
    }
    kwargs.update(overrides)
    return states._entry_state(entry, **kwargs)


@pytest.mark.parametrize(
    ("entry", "overrides", "expected"),
    [
        (replace(_SERVER, server_id=None), {}, "not_installed"),
        (_SERVER, {"assigned_servers": set()}, "not_on_agent"),
        (replace(_SERVER, auth_type="none"), {}, "ready"),
        (_SERVER, {}, "not_connected"),
        (_SERVER, {"credentials": {("server-1", "user"): {"status": "disabled"}}}, "not_connected"),
        (_SERVER, {"credentials": {("server-1", "user"): {"status": "needs_reauth"}}}, "needs_reauth"),
        (_SERVER, {"credentials": {("server-1", "user"): {"status": "pending_projection"}}}, "connecting"),
        (
            _SERVER,
            {"credentials": {("server-1", "user"): {"status": "active"}}, "pending_imports": {"server-1"}},
            "connecting",
        ),
        (_SERVER, {"credentials": {("server-1", "user"): {"status": "active"}}}, "ready"),
        (
            replace(_SERVER, auth_type="bearer"),
            {"credentials": {("server-1", "tenant"): {"status": "active"}}},
            "ready",
        ),
        (
            replace(_SERVER, auth_type="bearer"),
            {"credentials": {("server-1", "user"): {"status": "active"}}},
            "not_connected",
        ),
    ],
)
def test_mcp_entry_states(entry: DirectoryEntry, overrides: dict[str, Any], expected: str) -> None:
    assert _state(entry, **overrides) == (expected, None, ())


_READY = {"credentials": {("server-1", "user"): {"status": "active"}}}


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (
            {
                "reason": "missing_capabilities",
                "missing_capabilities": ["write"],
                "recent": False,
                "consecutive_failures": 0,
            },
            ("missing_capabilities", None, ("write",)),
        ),
        (
            {"reason": "needs_reauth", "missing_capabilities": [], "recent": False, "consecutive_failures": 0},
            ("needs_reauth", None, ()),
        ),
        (
            {"reason": "error", "missing_capabilities": [], "recent": True, "consecutive_failures": 3},
            ("failed", None, ()),
        ),
        (
            {"reason": "error", "missing_capabilities": [], "recent": True, "consecutive_failures": 2},
            ("ready", None, ()),
        ),
        (
            {"reason": "error", "missing_capabilities": [], "recent": False, "consecutive_failures": 9},
            ("ready", None, ()),
        ),
    ],
)
def test_failure_ledger_overrides_only_ready_entries(failure: dict[str, Any], expected: tuple) -> None:
    assert _state(_SERVER, failure=failure, **_READY) == expected
    assert _state(_SERVER, failure=failure)[0] == "not_connected"


@pytest.fixture
def acme_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(states.CONNECTION_PROVIDERS, "acme", SimpleNamespace(capabilities=("read", "write", "admin")))


def _record(status: str = "active", granted: tuple[str, ...] = ("read", "write")) -> SimpleNamespace:
    return SimpleNamespace(status=status, granted_capabilities=granted, label="Work account")


@pytest.mark.usefixtures("acme_provider")
@pytest.mark.parametrize(
    ("requirements", "record", "expected"),
    [
        ({}, None, ("not_on_agent", None, ())),
        ({"acme": {"read"}}, None, ("not_connected", None, ("read",))),
        ({"acme": {"read", "write"}}, _record(), ("ready", "Work account", ())),
        ({"acme": {"read", "admin"}}, _record(), ("missing_capabilities", "Work account", ("admin",))),
        ({"acme": {"read"}}, _record(status="needs_reauth"), ("needs_reauth", "Work account", ())),
        ({"acme": {"read"}}, _record(status="disabled"), ("not_connected", "Work account", ())),
    ],
)
def test_connection_entry_states(requirements: dict, record: SimpleNamespace | None, expected: tuple) -> None:
    connections = {"acme": record} if record is not None else {}
    assert _state(_CONNECTION, requirements=requirements, connections=connections) == expected
