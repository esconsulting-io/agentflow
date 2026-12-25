"""Cold-process catalog convergence for a populated optional Council installation."""

import asyncio
import hashlib
import json
import sys

from sqlalchemy import text

from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.catalog import list_agent_catalog
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.context.tool_context import current_auth_principal
from agentflow_core.database.connection import close_database, get_database, tenant_context
from tests.fixtures.fast_child import report_ready
from tests.fixtures.principals import authenticated_principal_fixture


async def probe(tenant: str, artifact_id: str, expected_digest: str, enabled: bool) -> None:
    report_ready()
    try:
        async with tenant_context(tenant):
            token = current_auth_principal.set(
                authenticated_principal_fixture(
                    user_id="council-profile-probe", tenant_name=tenant, token_scopes=("agentflow:admin",)
                )
            )
            try:
                db = await get_database()
                await bootstrap_tenant(db)
                artifact = await ArtifactService.get_artifact(artifact_id)
                assert artifact is not None and artifact.artifact_type == "model_council"
                assert (
                    hashlib.sha256(json.dumps(artifact.content, sort_keys=True).encode()).hexdigest() == expected_digest
                )
                member = await AgentDefinitionStore(db).get_agent_by_name("ModelCouncilAgent")
                assert member is not None and member.id == "c0dec0de-dead-beef-cafe-5ed1c0de0001"
                async with db.async_session_factory() as session:
                    archived, source, active = (
                        await session.execute(
                            text(
                                "SELECT t.archived_at, at.assignment_source, (at.archived_at IS NULL) AS "
                                "is_active FROM tools t JOIN agent_tools at ON at.tool_id=t.id JOIN agents a ON "
                                "a.id=at.agent_id WHERE t.name='model_council' AND a.name='MainAgent'"
                            )
                        )
                    ).one()
                assert (archived is None) == enabled
                assert (source, active) == ("user", True)
                assert AgentFactory.is_registered("ModelCouncilAgent") == enabled
                if enabled:
                    loaded = await AgentFactory.create_from_db(member.id)
                    assert loaded.__class__.__module__ == "agentflow_core.first_party.model_council.agent"
                else:
                    try:
                        await AgentFactory.create_from_db(member.id)
                    except ValueError as error:
                        assert "missing implementation" in str(error)
                    else:
                        raise AssertionError("Disabled system agent was instantiated")
                registry = DatabaseBackedRegistry()
                entries = await list_agent_catalog(registry)
                assert all(entry.name != "ModelCouncilAgent" for entry, _ in entries)
                main = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
                assert main is not None
                loaded = await AgentFactory.create_from_db(main.id)
                assert ("model_council" in {tool.name for tool in loaded.get_tools()}) == enabled
            finally:
                current_auth_principal.reset(token)
    finally:
        await close_database()
    print(json.dumps({"enabled": enabled, "history": "unchanged", "grant": "user-active"}))


if __name__ == "__main__":
    asyncio.run(probe(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4] == "enabled"))
