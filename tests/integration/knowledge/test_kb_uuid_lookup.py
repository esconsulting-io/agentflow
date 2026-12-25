"""Knowledge bases are looked up by UUID only; a KB name is rejected, never resolved."""

from __future__ import annotations

from fastapi import HTTPException
import pytest

from agentflow_core.app.endpoints.admin_scopes import _canonical_resource_binding_identity
from agentflow_core.knowledge.kb_lookup import (
    load_knowledge_base_for_runtime,
    load_knowledge_base_without_initialization,
)

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


async def test_kb_lookups_resolve_uuids_and_reject_names(source_kb):
    kb, _database = source_kb

    managed = await load_knowledge_base_without_initialization(kb.id.upper())
    assert managed is not None and managed.id == kb.id

    for lookup in (load_knowledge_base_for_runtime, load_knowledge_base_without_initialization):
        with pytest.raises(ValueError):
            await lookup(kb.name)


async def test_kb_resource_binding_identity_is_the_uuid_and_a_name_is_422(source_kb):
    kb, _database = source_kb

    assert await _canonical_resource_binding_identity(
        resource_type="knowledge-base", resource_id=kb.id.upper(), resolved_path=(), allow_unresolved=True
    ) == ("knowledge_base", kb.id)

    for allow_unresolved in (False, True):
        with pytest.raises(HTTPException) as raised:
            await _canonical_resource_binding_identity(
                resource_type="knowledge_base",
                resource_id=kb.name,
                resolved_path=(),
                allow_unresolved=allow_unresolved,
            )
        assert raised.value.status_code == 422
