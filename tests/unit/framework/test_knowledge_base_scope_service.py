from types import SimpleNamespace

import pytest

from agentflow_core.context.tool_context import clear_context, set_auth_principal, set_knowledge_base_scope
from agentflow_core.knowledge.knowledge_base_scope_service import (
    runtime_knowledge_base_assignment_authorizer,
)
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
from tests.utils.principal_fakes import principal_namespace

PRODUCT = ScopeRef(provider="fabrikam", scope_type="product", scope_id="product")
HQ = ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq")
ACCOUNT = ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-a")
SIBLING = ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-b")
HQ_KB = "11111111-1111-4111-8111-111111111111"
ACCOUNT_KB = "22222222-2222-4222-8222-222222222222"
SIBLING_KB = "33333333-3333-4333-8333-333333333333"
OWNERLESS_KB = "44444444-4444-4444-8444-444444444444"


class _Rows:
    def all(self):
        return [
            _row(HQ_KB, HQ),
            _row(ACCOUNT_KB, ACCOUNT),
            _row(SIBLING_KB, SIBLING),
            _row(OWNERLESS_KB, None),
        ]


class _Session:
    async def execute(self, _statement):
        return _Rows()


def _row(kb_id: str, owner: ScopeRef | None):
    return SimpleNamespace(
        id=kb_id,
        owner_provider=owner.provider if owner else None,
        owner_scope_type=owner.scope_type if owner else None,
        owner_scope_id=owner.scope_id if owner else None,
    )


@pytest.mark.parametrize("saved_scope", [False, True])
async def test_delegated_agent_assignments_use_shared_authority_not_root_agent_selection(saved_scope) -> None:
    projection = KnowledgeBaseScopeProjection(authority=KnowledgeBaseScopeAuthority((PRODUCT, HQ, ACCOUNT)))
    if saved_scope:
        set_knowledge_base_scope(projection)
    else:
        set_auth_principal(
            principal_namespace(
                runtime_provider="fabrikam",
                runtime_scope_path=[
                    {"provider": owner.provider, "scopeType": owner.scope_type, "scopeId": owner.scope_id}
                    for owner in (PRODUCT, HQ, ACCOUNT)
                ],
                runtime_context={
                    "effectiveConfigDetail": {
                        "effectiveResourceBindings": [
                            {"resource_type": "knowledge_base", "resource_id": kb_id, "binding_action": "add"}
                            for kb_id in (HQ_KB, ACCOUNT_KB)
                        ],
                        "governedResourceTypes": ["knowledge_base"],
                        "resourceDecisions": [],
                    }
                },
            )
        )
    try:
        authorizer = await runtime_knowledge_base_assignment_authorizer()
        authorization = await authorizer(
            [HQ_KB, ACCOUNT_KB, SIBLING_KB, OWNERLESS_KB],
            _Session(),
        )
    finally:
        clear_context()

    # A saved projection without bindings reaches tenant-wide KBs; the signed catalog binds only HQ and account KBs.
    tenant_wide = {OWNERLESS_KB} if saved_scope else set()
    assert authorization.readable_ids == frozenset({HQ_KB, ACCOUNT_KB, *tenant_wide})
    assert authorization.manageable_ids == frozenset({ACCOUNT_KB})


async def test_worker_without_saved_scope_only_sees_tenant_wide_knowledge_bases() -> None:
    clear_context()
    authorizer = await runtime_knowledge_base_assignment_authorizer()
    authorization = await authorizer([HQ_KB, ACCOUNT_KB, SIBLING_KB, OWNERLESS_KB], _Session())
    assert authorization.readable_ids == frozenset({OWNERLESS_KB})
    assert authorization.manageable_ids == frozenset({OWNERLESS_KB})


async def test_agent_recall_uses_saved_exact_ids_within_the_owner_path(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from agentflow_core.agents import agent as agent_module
    from agentflow_core.knowledge.catalog import KnowledgeBaseCatalogEntry

    catalog = [
        KnowledgeBaseCatalogEntry(id=HQ_KB, name="Inherited but excluded", description=None, owner_scope=HQ),
        KnowledgeBaseCatalogEntry(id=ACCOUNT_KB, name="Allowed", description=None, owner_scope=ACCOUNT),
    ]
    database = object()
    monkeypatch.setattr(agent_module, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(agent_module, "list_knowledge_bases", AsyncMock(return_value=catalog))
    set_knowledge_base_scope(
        KnowledgeBaseScopeProjection(
            authority=KnowledgeBaseScopeAuthority((PRODUCT, HQ, ACCOUNT)),
            effective_kb_ids=frozenset({ACCOUNT_KB}),
            exact_projection=True,
            runtime=True,
        )
    )
    try:
        agent = agent_module.Agent(name="Scoped recall")
        agent._db_agent_id = "recall-agent"
        assert [kb.id for kb in await agent.list_knowledge_bases()] == [ACCOUNT_KB]
    finally:
        clear_context()


@pytest.mark.parametrize("surface", ["runtime", "request"])
async def test_authorization_rejects_malformed_ids_before_database_access(monkeypatch, surface) -> None:
    from unittest.mock import AsyncMock

    from agentflow_core.app.endpoints.knowledge_bases import authorization
    from agentflow_core.database import connection as database_connection
    from agentflow_core.knowledge import knowledge_base_scope_service
    from tests.fixtures.principals import authenticated_principal_fixture

    clear_context()
    database = AsyncMock(side_effect=AssertionError("Malformed IDs must fail before checkout"))
    if surface == "runtime":
        monkeypatch.setattr(knowledge_base_scope_service, "get_database", database)
        authorizer = await runtime_knowledge_base_assignment_authorizer()
    else:
        monkeypatch.setattr(database_connection, "get_database", database)
        authorizer = await authorization.knowledge_base_assignment_authorizer(
            None,
            authenticated_principal_fixture(user_id="auth0|kb-authorizer-reader", tenant_name="kb-authorizer-test"),
        )
    with pytest.raises(ValueError, match="badly formed hexadecimal UUID string"):
        await authorizer([OWNERLESS_KB, "malformed"])
    database.assert_not_awaited()
