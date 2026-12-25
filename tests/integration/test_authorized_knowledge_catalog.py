"""Knowledge catalog authorization."""

from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Agent as AgentModel, AgentKnowledgeBases, KnowledgeBaseModel
from tests.fixtures.knowledge_bases import stored_config

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_live_prompt_catalog_matches_run_access_under_selection_and_execution_ceiling(processing_tool_catalog):
    """The advertised catalog and retrieval share assignment, privacy, availability and execution ceilings."""
    from agentflow_core.context.tool_context import clear_context, set_knowledge_base_scope, set_knowledge_bases
    from agentflow_core.database.connection import get_current_tenant
    from agentflow_core.knowledge.run_access import readable_run_knowledge_bases
    from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
    from agentflow_core.prompts.builtins.dynamic.available_knowledge_bases.PROMPT import _list_readable_knowledge_bases
    from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

    db = await get_database()
    agent_id = str(uuid4())
    user_id = canonical_test_user_id(f"catalog-parity-{agent_id}")
    rows = [
        KnowledgeBaseModel(id=uuid4(), name=f"{agent_id}-public", config=stored_config(), is_public=True),
        KnowledgeBaseModel(id=uuid4(), name=f"{agent_id}-owned", config=stored_config(), created_by_user_id=user_id),
        KnowledgeBaseModel(id=uuid4(), name=f"{agent_id}-private", config=stored_config()),
        KnowledgeBaseModel(
            id=uuid4(), name=f"{agent_id}-unavailable", config=stored_config(), is_public=True, available=False
        ),
        KnowledgeBaseModel(id=uuid4(), name=f"{agent_id}-unassigned", config=stored_config(), is_public=True),
    ]
    async with db.async_session_factory() as session:
        session.add(AgentModel(id=agent_id, name=f"CatalogParity{agent_id}", is_system_agent=False))
        session.add_all(rows)
        await session.flush()
        session.add_all(AgentKnowledgeBases(agent_id=agent_id, knowledge_base_id=row.id) for row in rows[:-1])
        await session.commit()
    try:
        set_full_context_fixture(None, get_current_tenant(), user_id, agent_id=agent_id)
        all_ids = [str(row.id) for row in rows]
        set_knowledge_bases(all_ids)
        for allowed in ({str(rows[0].id), str(rows[1].id)}, {str(rows[1].id)}):
            set_knowledge_base_scope(
                KnowledgeBaseScopeProjection(
                    authority=KnowledgeBaseScopeAuthority(), effective_kb_ids=frozenset(allowed), exact_projection=True
                )
            )
            advertised = await _list_readable_knowledge_bases(db=db, agent_id=agent_id, scope=all_ids)
            readable = await readable_run_knowledge_bases(all_ids, agent_id=agent_id)
            assert {entry.id for entry in advertised} == {str(entry.id) for entry in readable} == allowed
            assert [entry.name for entry in advertised] == sorted(row.name for row in rows if str(row.id) in allowed)
        # A wider requested selection cannot undo the run's explicit narrower selection.
        set_knowledge_base_scope(None)
        set_knowledge_bases([str(rows[0].id)])
        assert [
            entry.id for entry in await _list_readable_knowledge_bases(db=db, agent_id=agent_id, scope=all_ids)
        ] == [str(rows[0].id)]
    finally:
        clear_context()
        async with db.async_session_factory() as session:
            await session.execute(sa.delete(AgentModel).where(AgentModel.id == agent_id))
            await session.execute(
                sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id.in_([row.id for row in rows]))
            )
            await session.commit()
