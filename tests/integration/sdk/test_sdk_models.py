"""Integration test for ``client.models.list()``.

Exercises the SDK → transport → ``/api/v1/models`` → JSON → list[ModelInfo]
path. ``list`` requires auth (DEV_AUTH_BYPASS supplies the dev user in the
fixture) but does not touch the DB, so it's a clean per-request smoke.
"""

from __future__ import annotations

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_list_returns_models(sdk_client):
    from agentflow.models import ModelInfo

    models = await sdk_client.models.list()
    assert isinstance(models, list)
    assert all(isinstance(m, ModelInfo) for m in models)
