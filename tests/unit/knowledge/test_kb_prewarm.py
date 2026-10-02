"""Pre-warm is an optimisation and must never fail tenant startup."""

from __future__ import annotations

from typing import Any

import pytest

from framework.knowledge import kb_prewarm


@pytest.mark.asyncio
async def test_prewarm_failure_is_logged_and_does_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    warnings: list[dict[str, Any]] = []

    async def fail() -> None:
        raise RuntimeError("no provider key for the tenant embedding model")

    def record_warning(message: str, **kwargs: Any) -> None:
        warnings.append({"message": message, **kwargs})

    monkeypatch.setattr(kb_prewarm, "_prewarm_knowledge_base_search", fail)
    monkeypatch.setattr(kb_prewarm.logger, "warning", record_warning)

    await kb_prewarm.prewarm_knowledge_base_search()

    assert [warning["event"] for warning in warnings] == ["kb_prewarm.failed"]
    assert warnings[0]["data"] == {"error_type": "RuntimeError"}
    assert "no provider key" not in warnings[0]["message"]
