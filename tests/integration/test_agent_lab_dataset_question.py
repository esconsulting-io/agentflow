"""Reviewed Lab questions use the real dataset writer, without starting tools or evaluations."""

from uuid import UUID, uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import func, select

from agentflow_core.app import agent_lab_sessions
from agentflow_core.app.endpoints import agent_lab_datasets as rows, evals
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import EvaluationRun, ToolModel
from agentflow_core.evals.tool_behavior import tool_contract_hash
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.tool import Tool
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("source_kind", ["lab", "conversation"])
async def test_reviewed_lab_row_saves_exact_mocks_and_reference_once_without_dispatch(
    processing_tenant, isolate_tool_registry, source_kind
):
    db = await get_database()
    owner = authenticated_principal_fixture(
        user_id=canonical_test_user_id("lab-dataset-owner"),
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
    )
    actor = [owner]

    async def fixture_tool() -> dict:
        raise AssertionError("Copying a dataset question must not execute tools")

    tool = Tool(name="dataset_fixture_" + uuid4().hex, description="Dataset fixture", func=fixture_tool)
    isolate_tool_registry()
    tool_registry.register_tool(tool)
    async with db.async_session_factory() as session, session.begin():
        session.add(ToolModel(is_public=True, id=UUID(str(tool.id)), name=tool.name, source="system"))
    mock = {
        "tool_id": str(tool.id),
        "tool_name": tool.name,
        "contract_hash": tool_contract_hash(tool),
        "response": {"count": 7},
    }
    experiment = await ConversationService.create_conversation(
        owner_user_id=canonical_test_user_id("dataset-source-owner"),
        title="Research comparison",
        origin_type="agent_lab" if source_kind == "lab" else "user_chat",
        metadata={"agent_lab": {"candidates": []}},
    )
    grant = await ConversationService.upsert_grant(
        conversation_id=experiment.id,
        grantee_type="user",
        grantee_id=owner.user_id,
        access_level="viewer",
        grant_source="user",
    )
    message_id = "row_" + uuid4().hex
    await SystemEventStore.add_system_event_part(
        conversation_id=experiment.id,
        part_id=message_id,
        content="How many open tickets?",
        extra_metadata={
            agent_lab_sessions.AGENT_LAB_EVENT_KEY: agent_lab_sessions.AGENT_LAB_MESSAGE_EVENT,
            "tool_behavior": {"mode": "isolated", "tool_mocks": [mock]},
            "attachments": [{"private_content": "never copied"}],
            "hidden": "never copied",
        },
    )
    if source_kind == "conversation":
        message_id = "up_" + uuid4().hex
        await ConversationService.add_user_message_part(
            conversation_id=experiment.id,
            part_id=message_id,
            seq=100,
            content="How many open tickets?",
            enrichment_data={"private_context": "never copied"},
            turn_input={"kind": "text", "content": "Hidden model-visible context never copied"},
        )
    app = FastAPI()
    app.include_router(rows.router, prefix="/api/v1")
    app.include_router(rows.conversation_router, prefix="/api/v1")
    app.include_router(evals.router, prefix="/api/v1")
    app.dependency_overrides[rows.get_current_principal] = lambda: actor[0]
    source_path = f"/api/v1/agent-lab/sessions/{experiment.id}/messages/{message_id}/dataset-question"
    if source_kind == "conversation":
        source_path = f"/api/v1/conversations/{experiment.id}/parts/{message_id}/dataset-question"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        prepared = await client.get(source_path)
        assert prepared.status_code == 200, prepared.text
        row = prepared.json()
        expected_mocks = [mock] if source_kind == "lab" else []
        assert row == {
            "prompt": "How many open tickets?",
            "scenario_id": row["scenario_id"],
            "tool_behavior": {"mode": "isolated", "tool_mocks": [mock]} if source_kind == "lab" else None,
            "attachment_count": 1 if source_kind == "lab" else 0,
            "source": {
                "kind": source_kind,
                "conversation_id": experiment.id,
                "part_id": message_id,
                "sha256": row["source"]["sha256"],
            },
        }
        assert row["scenario_id"].startswith("lab-row-" if source_kind == "lab" else "conversation-turn-")
        created = await client.post(
            "/api/v1/evals/question-sets",
            json={
                "name": "Reviewed research cases",
                "questions": [
                    {
                        "turns": [
                            {
                                "question": "An existing case",
                                "expected_answer": "An existing reference",
                            }
                        ]
                    }
                ],
            },
        )
        assert created.status_code == 201, created.text
        question_set = created.json()
        item_id = "question_set_item_" + uuid4().hex
        body = {
            "create": True,
            "source": row["source"],
            "expected_updated_at": question_set["updated_at"],
            "question": {
                "turns": [
                    {
                        "question": row["prompt"],
                        "expected_answer": "Seven, supported by the ticket source.",
                        "turn_id": None,
                        "required_tool_calls": [],
                        "forbidden_tool_calls": [],
                    }
                ],
                "scenario_id": row["scenario_id"],
                "tool_mocks": expected_mocks,
                "eval_environment": None,
                **({"tool_effects_mode": row["tool_behavior"]["mode"]} if row["tool_behavior"] is not None else {}),
            },
        }
        target = f"/api/v1/evals/question-sets/{question_set['id']}"
        wrong_identity = {**body, "question": {**body["question"], "scenario_id": "another-source"}}
        assert (await client.put(f"{target}/questions/{item_id}", json=wrong_identity)).status_code == 409
        if source_kind == "lab":
            wrong_mocks = {**body, "question": {**body["question"], "tool_mocks": []}}
            assert (await client.put(f"{target}/questions/{item_id}", json=wrong_mocks)).status_code == 409
        saved = await client.put(f"{target}/questions/{item_id}", json=body)
        assert saved.status_code == 200, saved.text
        replay = await client.put(f"{target}/questions/{item_id}", json=body)
        assert replay.status_code == 409
        reloaded = (await client.get(target)).json()
        assert reloaded["question_item_ids"][-1] == item_id
        assert reloaded["questions"][-1] == body["question"]
        assert len(reloaded["questions"]) == 2
        variant = {
            **body,
            "expected_updated_at": reloaded["updated_at"],
            "question": {
                **body["question"],
                "scenario_id": row["scenario_id"] + "-reviewed-variant",
                "turns": [{**body["question"]["turns"][0], "expected_answer": "A separately reviewed reference"}],
            },
        }
        additional = await client.put(f"{target}/questions/question_set_item_{uuid4().hex}", json=variant)
        assert additional.status_code == 200, additional.text
        assert len(additional.json()["questions"]) == 3
        current = additional.json()
        await ConversationPartStore(db).update_conversation_part(message_id, {"content": "A changed source prompt"})
        changed = {
            **body,
            "expected_updated_at": current["updated_at"],
            "question": {**body["question"], "scenario_id": row["scenario_id"] + "-changed"},
        }
        refused = await client.put(f"{target}/questions/question_set_item_{uuid4().hex}", json=changed)
        assert refused.status_code == 409, refused.text
        assert await ConversationService.revoke_grant(experiment.id, grant.id)
        assert (await client.get(source_path)).status_code == 404
        refused = await client.put(f"{target}/questions/question_set_item_{uuid4().hex}", json=changed)
        assert refused.status_code == 404, refused.text
        assert (await client.get(target)).json()["questions"] == current["questions"]
        # Existing copies have independent dataset retention after their source grant is revoked.
        await ConversationService.upsert_grant(
            conversation_id=experiment.id,
            grantee_type="user",
            grantee_id=owner.user_id,
            access_level="viewer",
            grant_source="user",
        )
        legacy_id = "row_" + uuid4().hex
        await SystemEventStore.add_system_event_part(
            conversation_id=experiment.id,
            part_id=legacy_id,
            content="A historical prompt",
            extra_metadata={agent_lab_sessions.AGENT_LAB_EVENT_KEY: agent_lab_sessions.AGENT_LAB_MESSAGE_EVENT},
        )
        legacy = await client.get(source_path.replace(message_id, legacy_id))
        assert legacy.status_code == (200 if source_kind == "lab" else 404)
        if source_kind == "lab":
            assert legacy.json()["tool_behavior"] is None
        actor[0] = authenticated_principal_fixture(
            user_id=owner.user_id,
            tenant_name=processing_tenant,
            token_scopes=(),
        )
        assert (await client.get(source_path)).status_code == 403
        assert (
            await client.put(f"{target}/questions/question_set_item_{uuid4().hex}", json=changed)
        ).status_code == 403
        actor[0] = owner
        assert (await client.get(source_path.replace(message_id, "absent-row"))).status_code == 404
    async with db.async_session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(EvaluationRun)) == 0
