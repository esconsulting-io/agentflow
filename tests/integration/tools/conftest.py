"""Fixtures for the memory and wiki tool integration suites (see ``memory_wiki_harness``)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timezone
import os
import uuid

import httpx
import litellm
import pytest
import pytest_asyncio

from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.budget.funder_runtime import close_funder_runtime, runtime_authority, start_funder_runtime
from agentflow_core.budget.identity import TenantShardIdentity
from agentflow_core.budget.user_reconciliation import reconcile_users
from agentflow_core.config import settings as config
from agentflow_core.context.tool_context import clear_context
from agentflow_core.database.connection import (
    _tenant_database_registry,
    get_async_session,
    get_database,
    tenant_context,
)
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from tests.fixtures.principals import canonical_test_user_id
from tests.fixtures.session_database import clone_migrated_tenant
from tests.integration.tools.memory_wiki_harness import (
    PROVIDER_KEY,
    TENANT_PREFIX,
    DeterministicEmbeddingProvider,
    Tenant,
)
from tests.utils.real_data_factory import RealTestDataFactory


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def budget_runtime() -> AsyncIterator[None]:
    """The process-owned Redis admission pool every provider attempt is admitted through."""
    await start_funder_runtime()
    try:
        yield
    finally:
        await close_funder_runtime()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def embedding_provider() -> AsyncIterator[DeterministicEmbeddingProvider]:
    embedding_provider = DeterministicEmbeddingProvider()
    previous = litellm.aclient_session
    client = httpx.AsyncClient(transport=httpx.MockTransport(embedding_provider.handle))
    litellm.aclient_session = client
    litellm.in_memory_llm_clients_cache.flush_cache()
    with pytest.MonkeyPatch.context() as patch:
        from agentflow_core.llm import http_client as provider_http

        patch.setattr(provider_http, "get_shared_http_client", lambda: client)
        patch.setenv("OPENAI_API_KEY", PROVIDER_KEY)
        try:
            yield embedding_provider
        finally:
            litellm.aclient_session = previous
            litellm.in_memory_llm_clients_cache.flush_cache()
            await client.aclose()


@pytest_asyncio.fixture(loop_scope="module")
async def tenant(embedding_provider: DeterministicEmbeddingProvider, budget_runtime: None) -> AsyncIterator[Tenant]:
    """A disposable tenant database for one test: provisioned, migrated, bootstrapped, then dropped."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("memory and wiki tool integration tests require DATABASE_URL for a disposable tenant database")
    provisioner = TenantProvisioner()
    name = f"{TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    await clone_migrated_tenant(name)
    try:
        async with tenant_context(name):
            await bootstrap_tenant(await get_database())
            shard = TenantShardIdentity.from_tenant_database(
                environment=config.settings.ENVIRONMENT, tenant_database=name
            )
            period = datetime.now(timezone.utc).date().replace(day=1)
            assert await reconcile_users(
                get_async_session, runtime_authority(), tenant_id=name, shard=shard, period_start=period
            )
        embedding_provider.requests.clear()
        embedding_provider.fail_with = None
        yield Tenant(
            name=name,
            user_id=canonical_test_user_id(RealTestDataFactory.create_unique_id("memory-wiki-user")),
            other_user_id=canonical_test_user_id(RealTestDataFactory.create_unique_id("memory-wiki-other")),
            provider=embedding_provider,
        )
    finally:
        embedding_provider.fail_with = None
        clear_context()
        entry = _tenant_database_registry.detach_for_testing(name)
        if entry is not None:
            await entry.close()
        await provisioner.deprovision_tenant(name, force=True, deprovision_s3_bucket=False)


@pytest.fixture
def short_retry_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retry a transient provider failure at once: what these suites assert is the retry, not its 0.5-1 s pause."""
    from agentflow_core.bundled.tools.research import url_context
    from agentflow_core.bundled.tools.youtube import client_singleton
    from agentflow_core.integrations import web_search_client

    monkeypatch.setattr(web_search_client, "PROVIDER_RETRY_BACKOFF_SECONDS", (0.0, 0.01))
    monkeypatch.setattr(url_context, "FETCH_RETRY_BACKOFF_SECONDS", (0.0, 0.01))
    monkeypatch.setattr(client_singleton, "YOUTUBE_RETRY_BACKOFF_SECONDS", (0.0, 0.01))
