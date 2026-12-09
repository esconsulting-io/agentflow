"""Dispatch reuses current policy without caching mutable credentials across requests."""

import pytest

from framework.llm import litellm_service
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials
from tests.fixtures.fake_llm import ResolveCredentialsCall


@pytest.mark.parametrize("mode", ["platform", "byo", "active"])
async def test_dispatch_passes_current_policy_to_each_fresh_resolution(fake_tenant_llm, mode):
    before = ResolvedLiteLLMCredentials(params={"api_key": "local-before"}, credential_version_id="before")
    after = ResolvedLiteLLMCredentials(params={"api_key": "local-after"}, credential_version_id="after")
    kwargs = {"target_model": "openai/gpt-5.4", "credential_mode": mode}
    fake_tenant_llm.credentials = before
    first = await litellm_service._resolve_dispatch_credentials("tenant-a", **kwargs)
    fake_tenant_llm.credentials = after
    second = await litellm_service._resolve_dispatch_credentials("tenant-a", **kwargs)
    assert first.params["api_key"] == "local-before"
    assert second.params["api_key"] == "local-after"
    assert first.credential_version_id != second.credential_version_id
    fake_tenant_llm.credentials_error = RuntimeError("disabled by admin")
    with pytest.raises(RuntimeError, match="disabled by admin"):
        await litellm_service._resolve_dispatch_credentials("tenant-a", **kwargs)
    assert (
        fake_tenant_llm.credential_calls
        == [ResolveCredentialsCall(tenant_id="tenant-a", model="openai/gpt-5.4", credential_mode=mode)] * 3
    )
