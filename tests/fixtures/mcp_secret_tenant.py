"""Explicit standalone tenant for encrypted MCP unit records."""

import pytest


@pytest.fixture
def mcp_secret_tenant(monkeypatch):
    monkeypatch.setenv("TENANT", "tenant-a")
