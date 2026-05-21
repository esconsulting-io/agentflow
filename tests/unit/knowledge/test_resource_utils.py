import pytest

from framework.knowledge.internals.resource_utils import ResourceManager


class _TrackedResource:
    async def get_stats(self):
        return {"healthy": True}


@pytest.mark.asyncio
async def test_resource_manager_reports_live_resource_stats():
    manager = ResourceManager()
    resource = _TrackedResource()

    manager.register_resource("demo", resource)

    stats = await manager.get_stats("demo")

    assert stats["active_connections"] == 1
    assert stats["total_created"] == 1
    assert stats["detailed_stats"] == {"_TrackedResource": {"healthy": True}}
