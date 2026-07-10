"""
Unit tests for tool execution context propagation.
"""

import asyncio
from contextvars import copy_context

import pytest

from framework.context.tool_context import (
    AuthPrincipal,
    bind_client_capabilities_from_request_context,
    bind_resource_scopes_from_request_context,
    bind_tool_approval_policies_from_request_context,
    build_internal_proxy_principal,
    clear_context,
    get_agent_id,
    get_agent_name,
    get_artifacts,
    get_auth_principal,
    get_bearer_token,
    get_is_tenant_admin,
    get_knowledge_bases,
    get_memory_policy,
    get_personalization,
    get_skills,
    get_tenant_context,
    get_tool_approval_policy,
    has_approval_response_channel,
    is_interactive_client,
    set_agent_id,
    set_agent_name,
    set_artifacts,
    set_auth_principal,
    set_bearer_token,
    set_full_context,
    set_interactive_client,
    set_knowledge_bases,
    set_memory_policy,
    set_personalization,
    set_skills,
    set_tenant_context,
    set_tool_approval_policies,
)
from framework.database.connection import get_current_tenant, set_current_tenant
from framework.execution.runtime_context import RuntimeContext

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


@pytest.fixture(autouse=True)
def reset_tool_context():
    clear_context()
    yield
    clear_context()


def test_set_full_context_preserves_exact_values():
    set_full_context(
        bearer_token="token123",
        tenant_id="tenant-a",
        user_id="user-a",
        agent_id="agent-a",
    )

    tenant_id, user_id = get_tenant_context()
    assert get_bearer_token() == "token123"
    assert tenant_id == "tenant-a"
    assert user_id == "user-a"
    assert get_agent_id() == "agent-a"
    assert get_is_tenant_admin() is False
    assert get_auth_principal() == AuthPrincipal(
        principal_type="user",
        subject="user-a",
        user_id="user-a",
        tenant_id="tenant-a",
        raw_token="token123",
    )


def test_set_full_context_accepts_explicit_auth_principal():
    principal = AuthPrincipal(
        principal_type="machine",
        subject="client-a@clients",
        client_id="client-a",
        user_id="user-a",
        tenant_id="tenant-a",
        scopes=("agentflow:tools",),
        token_use="client_credentials",
    )

    set_full_context(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id="user-a",
        auth_principal=principal,
    )

    assert get_auth_principal() is principal


def test_build_internal_proxy_principal_sets_background_identity():
    principal = build_internal_proxy_principal(tenant_id="tenant-a", user_id="user-a")

    assert principal == AuthPrincipal(
        principal_type="internal_proxy",
        subject="agentflow-background-worker",
        user_id="user-a",
        tenant_id="tenant-a",
        scopes=("agentflow:background_async",),
        token_use="internal_proxy",
    )


def test_set_full_context_rejects_explicit_auth_principal_tenant_drift():
    principal = AuthPrincipal(
        principal_type="machine",
        subject="client-a@clients",
        client_id="client-a",
        user_id="user-a",
        tenant_id="other-tenant",
    )

    with pytest.raises(ValueError, match="auth_principal\\.tenant_id must match tenant_id"):
        set_full_context(
            bearer_token=None,
            tenant_id="tenant-a",
            user_id="user-a",
            auth_principal=principal,
        )


def test_set_full_context_rejects_explicit_auth_principal_user_drift():
    principal = AuthPrincipal(
        principal_type="user",
        subject="auth0|user-b",
        user_id="user-b",
        tenant_id="tenant-a",
    )

    with pytest.raises(ValueError, match="auth_principal\\.user_id must match user_id"):
        set_full_context(
            bearer_token=None,
            tenant_id="tenant-a",
            user_id="user-a",
            auth_principal=principal,
        )


def test_set_auth_principal_round_trip_and_clear():
    principal = AuthPrincipal(principal_type="user", subject="auth0|user", user_id="auth0|user")

    set_auth_principal(principal)
    assert get_auth_principal() is principal

    clear_context()

    assert get_auth_principal() is None


def test_set_full_context_tracks_tenant_admin_flag():
    set_full_context(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id="user-a",
        is_tenant_admin=True,
    )

    assert get_is_tenant_admin() is True

    clear_context()

    assert get_is_tenant_admin() is False


def test_set_full_context_starts_a_fresh_request_scope():
    set_full_context(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id="user-a",
    )
    set_agent_name("MainAgent")
    set_artifacts(["artifact-a"])
    set_knowledge_bases(["kb-a"])
    set_skills(["skill-a"])
    set_personalization({"voice": "friendly"})
    set_memory_policy({"include_user_core": True})

    set_full_context(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id="user-a",
    )

    assert get_agent_name() is None
    assert get_artifacts() is None
    assert get_knowledge_bases() is None
    assert get_skills() is None
    assert get_personalization() is None
    assert get_memory_policy() is None


def test_clear_context_resets_database_tenant_context():
    set_current_tenant("tenant-a")

    clear_context()

    assert get_current_tenant() is None


def test_set_bearer_token_rejects_blank_string():
    with pytest.raises(ValueError, match="bearer_token cannot be empty"):
        set_bearer_token("")


def test_set_bearer_token_rejects_surrounding_whitespace():
    with pytest.raises(ValueError, match="bearer_token cannot include leading or trailing whitespace"):
        set_bearer_token(" token123 ")


def test_set_tenant_context_rejects_blank_tenant():
    with pytest.raises(ValueError, match="tenant_id cannot be empty"):
        set_tenant_context("", "user-a")


def test_set_tenant_context_rejects_repaired_tenant():
    with pytest.raises(ValueError, match="tenant_id cannot include leading or trailing whitespace"):
        set_tenant_context(" tenant-a ", "user-a")


def test_set_agent_id_rejects_blank_agent():
    with pytest.raises(ValueError, match="agent_id cannot be empty"):
        set_agent_id("")


def test_set_agent_name_round_trip():
    assert get_agent_name() is None
    set_agent_name("RecordsTable")
    assert get_agent_name() == "RecordsTable"
    set_agent_name(None)
    assert get_agent_name() is None


def test_set_agent_name_rejects_blank():
    with pytest.raises(ValueError, match="agent_name cannot be empty"):
        set_agent_name("")


def test_clear_context_resets_agent_name():
    set_agent_name("MainAgent")
    clear_context()
    assert get_agent_name() is None


def test_tool_approval_policies_reject_malformed_names():
    with pytest.raises(
        ValueError,
        match="tool_approval_policies.never\\[\\] cannot include leading or trailing whitespace",
    ):
        set_tool_approval_policies({"never": [" approval_calc "]})


def test_tool_approval_policies_reject_null_bucket_values():
    with pytest.raises(ValueError, match="tool_approval_policies.never must be a list"):
        set_tool_approval_policies({"never": None})


def test_tool_approval_policies_reject_empty_bucket_values():
    with pytest.raises(ValueError, match="tool_approval_policies.never cannot be empty"):
        set_tool_approval_policies({"never": []})


def test_tool_approval_policies_reject_unknown_keys():
    with pytest.raises(ValueError, match="unsupported keys"):
        set_tool_approval_policies({"sometimes": ["approval_calc"]})


def test_tool_approval_policies_reject_empty_object_policy():
    with pytest.raises(ValueError, match="tool approval policy must include at least one tool name"):
        set_tool_approval_policies({})


def test_tool_approval_policies_use_exact_name():
    set_tool_approval_policies({"never": ["approval_calc"], "always": ["send_email"]})

    assert get_tool_approval_policy("approval_calc") == "never"
    assert get_tool_approval_policy("send_email") == "always"
    assert get_tool_approval_policy("other_tool") is None


def test_tool_approval_policies_bind_from_runtime_context():
    request_context = RuntimeContext(tool_approval_policies={"never": ["approval_calc"]})

    bind_tool_approval_policies_from_request_context(request_context)

    assert get_tool_approval_policy("approval_calc") == "never"


def test_client_capability_bind_respects_machine_principal():
    set_full_context(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id="user-a",
        auth_principal=AuthPrincipal(
            principal_type="machine",
            subject="client-a",
            user_id="user-a",
            tenant_id="tenant-a",
        ),
    )

    bind_client_capabilities_from_request_context(RuntimeContext())

    assert is_interactive_client() is False


def test_client_capability_bind_preserves_explicit_approval_response_channel_for_machine_principal():
    set_full_context(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id="user-a",
        auth_principal=AuthPrincipal(
            principal_type="machine",
            subject="client-a",
            user_id="user-a",
            tenant_id="tenant-a",
        ),
    )

    bind_client_capabilities_from_request_context(
        RuntimeContext(automated=True, approval_response_channel=True, origin_type="workflow_chat")
    )

    assert is_interactive_client() is False
    assert has_approval_response_channel() is True


def test_client_capability_bind_respects_internal_proxy_principal():
    set_full_context(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id="user-a",
        auth_principal=build_internal_proxy_principal(tenant_id="tenant-a", user_id="user-a"),
    )

    bind_client_capabilities_from_request_context(RuntimeContext())

    assert is_interactive_client() is False


def test_client_capability_bind_ignores_missing_request_context():
    set_interactive_client(False)

    bind_client_capabilities_from_request_context(None)

    assert is_interactive_client() is False


def test_resource_scopes_bind_from_runtime_context_preserves_empty_allowlists():
    request_context = RuntimeContext(knowledge_bases=[], skills=["skill_a"], artifacts=[])

    bind_resource_scopes_from_request_context(request_context)

    assert get_knowledge_bases() == []
    assert get_skills() == ["skill_a"]
    assert get_artifacts() == []


def test_resource_scope_setters_snapshot_cache_across_copied_contexts():
    set_knowledge_bases(["kb-parent"])
    set_skills(["skill-parent"])
    set_artifacts(["artifact-parent"])
    set_tool_approval_policies({"never": ["approval_parent"]})

    child_context = copy_context()
    child_context.run(set_knowledge_bases, ["kb-child"])
    child_context.run(set_skills, ["skill-child"])
    child_context.run(set_artifacts, ["artifact-child"])
    child_context.run(set_tool_approval_policies, {"always": ["approval_child"]})

    assert get_knowledge_bases() == ["kb-parent"]
    assert get_skills() == ["skill-parent"]
    assert get_artifacts() == ["artifact-parent"]
    assert get_tool_approval_policy("approval_parent") == "never"
    assert get_tool_approval_policy("approval_child") is None

    assert child_context.run(get_knowledge_bases) == ["kb-child"]
    assert child_context.run(get_skills) == ["skill-child"]
    assert child_context.run(get_artifacts) == ["artifact-child"]
    assert child_context.run(get_tool_approval_policy, "approval_child") == "always"
    assert child_context.run(get_tool_approval_policy, "approval_parent") is None


async def test_resource_scope_setters_isolate_parallel_child_tasks():
    set_artifacts(["artifact-parent"])

    async def child_scope(artifact_id: str) -> list[str] | None:
        set_artifacts([artifact_id])
        await asyncio.sleep(0)
        return get_artifacts()

    left_artifacts, right_artifacts = await asyncio.gather(
        child_scope("artifact-left"),
        child_scope("artifact-right"),
    )

    assert left_artifacts == ["artifact-left"]
    assert right_artifacts == ["artifact-right"]
    assert get_artifacts() == ["artifact-parent"]


def test_resource_scopes_bind_ignores_missing_request_context():
    bind_resource_scopes_from_request_context(
        RuntimeContext(knowledge_bases=["kb_a"], skills=["skill_a"], artifacts=["artifact_a"])
    )

    bind_resource_scopes_from_request_context(None)

    assert get_knowledge_bases() == ["kb_a"]
    assert get_skills() == ["skill_a"]
    assert get_artifacts() == ["artifact_a"]


def test_resource_scopes_bind_from_runtime_context_clears_missing_scopes():
    bind_resource_scopes_from_request_context(
        RuntimeContext(knowledge_bases=["kb_a"], skills=["skill_a"], artifacts=["artifact_a"])
    )

    bind_resource_scopes_from_request_context(RuntimeContext())

    assert get_knowledge_bases() is None
    assert get_skills() is None
    assert get_artifacts() is None


def test_runtime_context_payload_preserves_resource_scopes():
    request_context = RuntimeContext(knowledge_bases=["kb_a"], skills=[], artifacts=["artifact_a"])

    payload = request_context.to_payload()
    restored = RuntimeContext.from_payload(payload)

    assert payload["knowledge_bases"] == ["kb_a"]
    assert payload["skills"] == []
    assert payload["artifacts"] == ["artifact_a"]
    assert restored.knowledge_bases == ["kb_a"]
    assert restored.skills == []
    assert restored.artifacts == ["artifact_a"]


def test_run_scoped_catalog_allowlists_require_exact_strings():
    set_knowledge_bases(["kb_a"])
    set_skills(["skill_a"])
    set_artifacts(["artifact_a"])

    assert get_knowledge_bases() == ["kb_a"]
    assert get_skills() == ["skill_a"]
    assert get_artifacts() == ["artifact_a"]

    with pytest.raises(ValueError, match="knowledge_base_ids\\[\\] cannot include leading or trailing whitespace"):
        set_knowledge_bases([" kb_a "])
    with pytest.raises(ValueError, match="skill_ids\\[\\] cannot be empty"):
        set_skills([""])
    with pytest.raises(ValueError, match="artifact_ids\\[\\] must be a string"):
        set_artifacts([123])  # type: ignore[list-item]


def test_set_full_context_requires_tenant_id():
    with pytest.raises(ValueError, match="tenant_id is required"):
        set_full_context(
            bearer_token="token123",
            tenant_id=None,
            user_id="user-a",
        )


def test_set_full_context_requires_user_id():
    with pytest.raises(ValueError, match="user_id is required"):
        set_full_context(
            bearer_token="token123",
            tenant_id="tenant-a",
            user_id=None,
        )
