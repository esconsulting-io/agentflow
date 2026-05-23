"""
Unit tests for tool execution context propagation.
"""

import pytest

from framework.context.tool_context import (
    clear_context,
    get_agent_id,
    get_agent_name,
    get_artifacts,
    get_bearer_token,
    get_is_tenant_admin,
    get_knowledge_bases,
    get_memory_policy,
    get_personalization,
    get_skills,
    get_tenant_context,
    set_agent_id,
    set_agent_name,
    set_artifacts,
    set_bearer_token,
    set_full_context,
    set_knowledge_bases,
    set_memory_policy,
    set_personalization,
    set_skills,
    set_tenant_context,
)
from framework.database.connection import get_current_tenant, set_current_tenant

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


@pytest.fixture(autouse=True)
def reset_tool_context():
    clear_context()
    yield
    clear_context()


def test_set_full_context_normalizes_values():
    set_full_context(
        bearer_token="  token123  ",
        tenant_id="  tenant-a  ",
        user_id="  user-a  ",
        agent_id="  agent-a  ",
    )

    tenant_id, user_id = get_tenant_context()
    assert get_bearer_token() == "token123"
    assert tenant_id == "tenant-a"
    assert user_id == "user-a"
    assert get_agent_id() == "agent-a"
    assert get_is_tenant_admin() is False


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
        set_bearer_token("   ")


def test_set_tenant_context_rejects_blank_tenant():
    with pytest.raises(ValueError, match="tenant_id cannot be empty"):
        set_tenant_context("   ", "user-a")


def test_set_agent_id_rejects_blank_agent():
    with pytest.raises(ValueError, match="agent_id cannot be empty"):
        set_agent_id("   ")


def test_set_agent_name_round_trip():
    assert get_agent_name() is None
    set_agent_name("RecordsTable")
    assert get_agent_name() == "RecordsTable"
    set_agent_name(None)
    assert get_agent_name() is None


def test_set_agent_name_rejects_blank():
    with pytest.raises(ValueError, match="agent_name cannot be empty"):
        set_agent_name("   ")


def test_clear_context_resets_agent_name():
    set_agent_name("MainAgent")
    clear_context()
    assert get_agent_name() is None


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
