"""Tenant ownership contracts shared by history and result caches."""

from __future__ import annotations

import pytest

from agentflow_core.context.tool_context import clear_context, set_tenant_context
from agentflow_core.conversations import history_rebuilder
from agentflow_core.database.connection import set_current_tenant
from agentflow_core.result_cache import sources as result_cache
from tests.utils.real_data_factory import RealTestDataFactory


@pytest.fixture(autouse=True)
def _clear_tenant_context():
    set_current_tenant(None)
    clear_context()
    yield
    clear_context()
    set_current_tenant(None)


def test_history_cache_scopes_to_tool_tenant_and_result_cache_has_no_label():
    db_tenant = RealTestDataFactory.create_unique_id("db_tenant")
    tool_tenant = RealTestDataFactory.create_unique_id("tool_tenant")
    conversation_id = RealTestDataFactory.create_unique_id("conversation")
    cache_id = f"cr_{RealTestDataFactory.create_unique_id('cache')}"
    set_current_tenant(db_tenant)
    set_tenant_context(tool_tenant)

    assert history_rebuilder._cache_key(conversation_id) == f"{tool_tenant}:{conversation_id}"

    predicate = result_cache._scoped_predicate(conversation_id, cache_id)
    assert predicate is not None
    compiled = str(predicate.compile(compile_kwargs={"literal_binds": True}))
    # The tenant database selects the tenant; the predicate carries no tenant label (CQ-036).
    assert repr(tool_tenant) not in compiled
    assert repr(db_tenant) not in compiled


def test_history_and_result_caches_fail_closed_without_tool_tenant():
    db_tenant = RealTestDataFactory.create_unique_id("db_tenant")
    conversation_id = RealTestDataFactory.create_unique_id("conversation")
    cache_id = f"cr_{RealTestDataFactory.create_unique_id('cache')}"
    set_current_tenant(db_tenant)

    assert history_rebuilder._cache_key(conversation_id) is None
    assert result_cache._scoped_predicate(conversation_id, cache_id) is None
