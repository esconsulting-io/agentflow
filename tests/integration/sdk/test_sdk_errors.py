"""Integration tests for SDK error mapping.

Verifies that typed errors from ``agentflow.errors`` are raised on the
correct HTTP status codes when the SDK hits a real FastAPI endpoint.
"""

from __future__ import annotations

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_unknown_path_maps_to_not_found(sdk_client):
    """A bare 404 on an unknown path must surface as ``NotFoundError``, not
    the generic ``AgentFlowError``. Guards against a regression where the
    transport's status-to-exception table loses the 404 branch. Doesn't
    touch the DB — an unmapped path 404s at the router, before any handler
    runs.
    """
    from agentflow.errors import NotFoundError

    with pytest.raises(NotFoundError):
        await sdk_client._transport.get_json("/api/v1/definitely-not-a-real-path")
