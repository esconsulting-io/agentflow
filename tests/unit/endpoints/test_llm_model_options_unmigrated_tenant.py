"""Model options keep listing the catalog when the tenant has no llm_configurations table."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from sqlalchemy.exc import ProgrammingError

from app.endpoints import llm as llm_endpoint

pytestmark = pytest.mark.unit


class _DatabaseError(Exception):
    def __init__(self, message: str, sqlstate: str) -> None:
        super().__init__(message)
        self.pgcode = sqlstate
        self.sqlstate = sqlstate


class _Session:
    def __init__(self, sqlstate: str) -> None:
        self._sqlstate = sqlstate

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def execute(self, *_args, **_kwargs):
        raise ProgrammingError(
            "SELECT ... FROM llm_configurations", {}, _DatabaseError("llm_configurations", self._sqlstate)
        )


def _service_over_failing_database(monkeypatch, sqlstate: str):
    service = llm_endpoint.get_tenant_llm_service()

    class _Database:
        def async_session_factory(self):
            return _Session(sqlstate)

    @asynccontextmanager
    async def database_for_tenant(_tenant_id):
        yield _Database()

    async def no_platform_key(_provider):
        return None

    bedrock_access = service.get_bedrock_accessible_model_ids

    async def bedrock_access_without_platform_chain(tenant_id, *, credential_mode, **kwargs):
        if credential_mode == "platform":
            return frozenset()
        return await bedrock_access(tenant_id, credential_mode=credential_mode, **kwargs)

    monkeypatch.setattr(service, "_database_for_tenant", database_for_tenant)
    monkeypatch.setattr(service, "_get_platform_api_key", no_platform_key)
    monkeypatch.setattr(service, "get_bedrock_accessible_model_ids", bedrock_access_without_platform_chain)
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "XAI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    return service


@pytest.mark.asyncio
async def test_model_options_tolerate_a_missing_provider_configuration_table(monkeypatch) -> None:
    _service_over_failing_database(monkeypatch, "42P01")

    catalog, byo, workspace_model = await llm_endpoint._model_options_for_tenant("tenant-unmigrated")
    assert workspace_model is None

    assert catalog and byo
    # Discovery still needs stored credentials; the route maps this to 400, not 500.
    with pytest.raises(ValueError, match="Stored Bedrock credentials are required"):
        await llm_endpoint._model_options_for_tenant("tenant-unmigrated", refresh_bedrock=True)


@pytest.mark.asyncio
async def test_model_options_do_not_swallow_other_database_errors(monkeypatch) -> None:
    _service_over_failing_database(monkeypatch, "42703")

    with pytest.raises(ProgrammingError):
        await llm_endpoint._model_options_for_tenant("tenant-broken")
