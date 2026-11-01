"""Every committed writer of ``artifacts`` / ``agent_artifacts`` busts the cache.

One test per wired write path. Each seeds a live entry for a tenant, runs the
path, and asserts the entry is gone — so deleting the invalidation from that
path fails exactly one test and names it.

The paths are the three funnels every writer reaches:

* ``invalidate_runtime_caches_after_commit`` — the post-commit hook that agent
  update, sub-agent create/update/delete, and every agent-resource attach or
  detach already call.
* ``_invalidate_artifact_catalog_caches`` — the artifact-type endpoint helper
  called by create, save-from-draft, update, delete, availability, attach and
  detach.
* ``_sync_resource_catalog`` — tenant bootstrap convergence, which upserts
  ``artifacts`` rows and grants ``agent_artifacts`` rows.
"""

from __future__ import annotations

from typing import Any

import pytest

from framework.artifacts import catalog
from framework.artifacts.catalog import clear_agent_artifact_names_cache
from framework.database.connection import set_current_tenant

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]

_ENTRY = (frozenset({("id-report", "report")}), "0")


@pytest.fixture(autouse=True)
def _clean_cache():
    clear_agent_artifact_names_cache()
    yield
    clear_agent_artifact_names_cache()
    set_current_tenant(None)


def _seed(*tenants: str) -> None:
    for tenant in tenants:
        catalog._agent_artifact_names_cache.set((tenant, "agent-1"), _ENTRY)


def _cached_tenants() -> set[str]:
    return {tenant for tenant, _agent in catalog._agent_artifact_names_cache}


class _NoopToolState:
    def invalidate_tenant_state(self) -> None:
        return None


class _NoopRegistry:
    async def invalidate_cache(self, _agent_id: str | None = None) -> None:
        return None


class _NoopResourceCatalogDb:
    async def apply_resource_assignment_exclusions(self, **_kwargs) -> None:
        return None

    async def assign_default_resources_if_absent(
        self,
        *,
        skill_assignments: list[tuple[str, str]],
        artifact_assignments: list[tuple[str, str]],
    ) -> None:
        assert skill_assignments == []
        assert artifact_assignments == []


@pytest.mark.asyncio
async def test_post_commit_runtime_invalidation_drops_the_committing_tenant() -> None:
    """Agent/sub-agent/resource mutations all land here after they commit.

    Missing this hook means an artifact attached to an agent — or an agent's
    whole artifact selection being replaced — is invisible for a full TTL.
    """
    from app.endpoints.shared import invalidate_runtime_caches_after_commit

    _seed("tenant-a", "tenant-b")
    set_current_tenant("tenant-a")

    await invalidate_runtime_caches_after_commit(
        "agent-1",
        tools=True,
        operation="artifact attachment",
        tool_state=_NoopToolState(),
        registry_factory=_NoopRegistry,
    )

    assert _cached_tenants() == {"tenant-b"}


@pytest.mark.asyncio
async def test_attached_artifact_becomes_visible_in_a_previously_empty_prompt(monkeypatch) -> None:
    """A warm worker must expose a newly assigned type on the very next turn."""
    from app.endpoints.shared import invalidate_runtime_caches_after_commit
    from framework.context.tool_context import clear_context
    from framework.prompts import block_registry
    from framework.prompts.block_registry import PromptBlockEmpty, PromptBlockRegistration, PromptBlockRegistry
    from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

    async def no_redis():
        return None

    registry = PromptBlockRegistry()
    monkeypatch.setattr(block_registry, "prompt_block_registry", registry)
    monkeypatch.setattr("framework.utils.redis_pool.get_shared_redis", no_redis)
    set_current_tenant("tenant-a")
    set_full_context_fixture(tenant_id="tenant-a", user_id=canonical_test_user_id("artifact-author"), bearer_token=None)
    assigned = False

    async def catalog_prompt():
        if not assigned:
            raise PromptBlockEmpty()
        return "<artifact><name>custom_artifact_delivery</name><label>Delivery status</label></artifact>"

    registry._register(
        PromptBlockRegistration(name="available_artifacts", agents=["MainAgent"], builder=catalog_prompt, ttl=300)
    )
    try:
        assert await registry.build_blocks("MainAgent") == {}
        assigned = True
        assert await registry.build_blocks("MainAgent") == {}
        await invalidate_runtime_caches_after_commit(
            "agent-1",
            tools=True,
            operation="artifact attachment",
            tool_state=_NoopToolState(),
            registry_factory=_NoopRegistry,
        )
        assert await registry.build_blocks("MainAgent") == {
            "available_artifacts": "<available_artifacts>\n"
            "<artifact><name>custom_artifact_delivery</name><label>Delivery status</label></artifact>\n"
            "</available_artifacts>"
        }
    finally:
        clear_context()


@pytest.mark.asyncio
async def test_post_commit_runtime_invalidation_runs_before_a_failing_registry_lookup() -> None:
    """The registry branch returns early on failure; the cache must already be clear."""
    from app.endpoints.shared import invalidate_runtime_caches_after_commit

    def _broken_registry():
        raise RuntimeError("registry unavailable")

    _seed("tenant-a")
    set_current_tenant("tenant-a")

    await invalidate_runtime_caches_after_commit(
        tools=False,
        operation="artifact type deletion",
        tool_state=_NoopToolState(),
        registry_factory=_broken_registry,
    )

    assert _cached_tenants() == set()


def test_artifact_type_catalog_invalidation_drops_the_named_tenant() -> None:
    """Artifact-type CRUD, availability and agent attach/detach route through here."""
    from app.endpoints.artifact_types import _invalidate_artifact_catalog_caches

    _seed("tenant-a", "tenant-b")

    _invalidate_artifact_catalog_caches("tenant-a")

    assert _cached_tenants() == {"tenant-b"}


@pytest.mark.asyncio
async def test_tenant_bootstrap_resource_sync_drops_the_bootstrapped_tenant(monkeypatch) -> None:
    """Convergence rewrites ``artifacts`` and grants ``agent_artifacts`` rows.

    A warm process that re-runs bootstrap would otherwise keep serving the
    pre-convergence catalog.
    """
    from framework.bootstrap import tenant_bootstrap

    monkeypatch.setattr(tenant_bootstrap, "_retire_removed_system_skills", _no_skills_retired)
    monkeypatch.setattr("framework.skills.defaults.load_skill_defaults", lambda **_kwargs: [])
    monkeypatch.setattr("framework.artifacts.defaults.load_artifact_defaults", lambda **_kwargs: [])

    _seed("tenant-a", "tenant-b")
    set_current_tenant("tenant-a")

    assert await tenant_bootstrap._sync_resource_catalog(_NoopResourceCatalogDb()) == (0, 0)

    assert _cached_tenants() == {"tenant-b"}


async def _no_skills_retired(_db: Any, *, active_skill_ids: list[str]) -> int:
    return 0
