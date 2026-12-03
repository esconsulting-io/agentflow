"""Dispatch reuses current policy without caching mutable credentials across requests."""

from unittest.mock import AsyncMock

import pytest

from framework.llm import litellm_service
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials


@pytest.mark.parametrize("mode", ["platform", "byo", "active"])
async def test_dispatch_passes_current_policy_to_each_fresh_resolution(monkeypatch, mode):
    before = ResolvedLiteLLMCredentials(params={"api_key": "local-before"}, credential_version_id="before")
    after = ResolvedLiteLLMCredentials(params={"api_key": "local-after"}, credential_version_id="after")
    resolver = AsyncMock(side_effect=[before, after, RuntimeError("disabled by admin")])
    monkeypatch.setattr(litellm_service, "resolve_tenant_litellm_credentials", resolver)
    kwargs = {"target_model": "openai/gpt-5.4", "credential_mode": mode}
    first = await litellm_service._resolve_dispatch_credentials("tenant-a", **kwargs)
    second = await litellm_service._resolve_dispatch_credentials("tenant-a", **kwargs)
    assert first.params["api_key"] == "local-before"
    assert second.params["api_key"] == "local-after"
    assert first.credential_version_id != second.credential_version_id
    with pytest.raises(RuntimeError, match="disabled by admin"):
        await litellm_service._resolve_dispatch_credentials("tenant-a", **kwargs)
    assert resolver.await_count == 3
    resolver.assert_awaited_with("tenant-a", "openai/gpt-5.4", credential_mode=mode)
