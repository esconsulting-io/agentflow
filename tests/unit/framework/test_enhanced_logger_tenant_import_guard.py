import json
import logging
from types import SimpleNamespace

import pytest

from agentflow_core.database.connection import tenant_context
from agentflow_core.observability.enhanced_logger import DatadogHandler


async def test_logs_keep_the_tenant_from_emission_after_nested_scopes_exit(monkeypatch: pytest.MonkeyPatch):
    delivered = []

    def send(_url, *, data, **_kwargs):
        delivered.extend(json.loads(data))
        return SimpleNamespace(status_code=202)

    monkeypatch.setattr("agentflow_core.observability.enhanced_logger.requests.post", send)
    handler = DatadogHandler(api_key="test-key", flush_interval=60)
    try:
        handler.emit(logging.makeLogRecord({"msg": "outside"}))
        async with tenant_context("tenant-alpha"):
            handler.emit(logging.makeLogRecord({"msg": "alpha"}))
            async with tenant_context("tenant-beta"):
                handler.emit(logging.makeLogRecord({"msg": "beta"}))
            handler.emit(logging.makeLogRecord({"msg": "alpha-restored"}))
        handler.emit(logging.makeLogRecord({"msg": "outside-restored"}))
    finally:
        handler.close()

    assert [(entry["message"], entry.get("tenant")) for entry in delivered] == [
        ("outside", None),
        ("alpha", "tenant-alpha"),
        ("beta", "tenant-beta"),
        ("alpha-restored", "tenant-alpha"),
        ("outside-restored", None),
    ]
