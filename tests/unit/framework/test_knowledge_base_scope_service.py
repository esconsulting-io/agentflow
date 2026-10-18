from types import SimpleNamespace

import pytest

from framework.context.tool_context import clear_context, set_knowledge_base_scope
from framework.knowledge.scope_policy import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
from framework.plugins.contracts import ScopeRef
from framework.services.knowledge_base_scope_service import (
    runtime_knowledge_base_assignment_authorizer,
    runtime_visible_knowledge_base_scope,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

PRODUCT = ScopeRef(provider="xplor", scope_type="product", scope_id="product")
HQ = ScopeRef(provider="xplor", scope_type="hq", scope_id="hq")
ACCOUNT = ScopeRef(provider="xplor", scope_type="account", scope_id="account-a")
SIBLING = ScopeRef(provider="xplor", scope_type="account", scope_id="account-b")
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


@pytest.mark.asyncio
async def test_delegated_agent_assignments_use_shared_authority_not_root_agent_selection() -> None:
    projection = KnowledgeBaseScopeProjection(authority=KnowledgeBaseScopeAuthority((PRODUCT, HQ, ACCOUNT)))
    set_knowledge_base_scope(projection)
    try:
        authorizer = await runtime_knowledge_base_assignment_authorizer()
        assert authorizer is not None
        authorization = await authorizer(
            [HQ_KB, ACCOUNT_KB, SIBLING_KB, OWNERLESS_KB],
            _Session(),
        )
    finally:
        clear_context()

    assert authorization.readable_ids == frozenset({HQ_KB, ACCOUNT_KB})
    assert authorization.manageable_ids == frozenset({ACCOUNT_KB})


@pytest.mark.asyncio
async def test_strict_worker_without_saved_scope_denies_every_knowledge_base(monkeypatch) -> None:
    monkeypatch.setenv("AGENTFLOW_KB_SCOPE_ENFORCEMENT", "strict")
    clear_context()

    authorizer = await runtime_knowledge_base_assignment_authorizer()
    assert authorizer is not None
    authorization = await authorizer([HQ_KB, ACCOUNT_KB])

    assert authorization.readable_ids == frozenset()
    assert authorization.manageable_ids == frozenset()
    assert await runtime_visible_knowledge_base_scope([HQ_KB, ACCOUNT_KB]) == []


@pytest.mark.asyncio
async def test_compatible_worker_without_saved_scope_only_sees_ownerless_legacy(monkeypatch) -> None:
    monkeypatch.setenv("AGENTFLOW_KB_SCOPE_ENFORCEMENT", "compatible")
    clear_context()
    authorizer = await runtime_knowledge_base_assignment_authorizer()
    assert authorizer is not None
    authorization = await authorizer([HQ_KB, ACCOUNT_KB, SIBLING_KB, OWNERLESS_KB], _Session())
    assert authorization.readable_ids == frozenset({OWNERLESS_KB})
    assert authorization.manageable_ids == frozenset({OWNERLESS_KB})
