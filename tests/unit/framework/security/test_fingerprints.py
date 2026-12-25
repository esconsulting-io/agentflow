from __future__ import annotations

import hashlib
import uuid

import pytest

from agentflow_core.security.fingerprints import credential_fingerprint
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService


@pytest.mark.protected_behavior("security-0293")
def test_credential_fingerprint_matches_persisted_value_and_is_not_a_raw_digest() -> None:
    credential = "sk-secret-value"

    fingerprint = credential_fingerprint(credential)

    assert fingerprint == "85032df1c71a3ee9065be59e3b70a7a40becd404c138fcb7a72c13200a525b02"
    assert fingerprint != hashlib.sha256(credential.encode()).hexdigest()


@pytest.mark.protected_behavior("security-0292")
def test_credential_fingerprint_distinguishes_credentials() -> None:
    assert credential_fingerprint("first") != credential_fingerprint("second")


@pytest.mark.protected_behavior("security-0294")
async def test_repeated_credential_resolution_derives_each_fingerprint_once(monkeypatch) -> None:
    """Resolving the same tenant/provider credential again must not rerun PBKDF2 on the event loop."""
    real_pbkdf2 = hashlib.pbkdf2_hmac
    pbkdf2_calls = 0

    def counting_pbkdf2(*args, **kwargs):
        nonlocal pbkdf2_calls
        pbkdf2_calls += 1
        return real_pbkdf2(*args, **kwargs)

    async def no_secrets_manager_key(_provider: str) -> None:
        return None

    monkeypatch.setattr(hashlib, "pbkdf2_hmac", counting_pbkdf2)
    service = TenantLLMService()
    monkeypatch.setattr(service.secrets_manager, "get_api_key", no_secrets_manager_key)
    tenant_id = str(uuid.uuid4())
    monkeypatch.setenv("OPENAI_API_KEY", f"sk-{uuid.uuid4()}")

    first = await service.resolve_litellm_credentials(tenant_id, "openai/probe", credential_mode="platform")
    calls_after_first = pbkdf2_calls
    second = await service.resolve_litellm_credentials(tenant_id, "openai/probe", credential_mode="platform")

    assert calls_after_first == 1
    assert pbkdf2_calls == 1
    assert second.credential_version_id == first.credential_version_id

    monkeypatch.setenv("OPENAI_API_KEY", f"sk-{uuid.uuid4()}")
    rotated = await service.resolve_litellm_credentials(tenant_id, "openai/probe", credential_mode="platform")

    assert pbkdf2_calls == 2
    assert rotated.credential_version_id != first.credential_version_id
    assert rotated.billing_scope_id == first.billing_scope_id
