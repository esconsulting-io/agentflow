from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.endpoints import journey_webhook
from app.middleware.auth0_middleware import Auth0User


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(journey_webhook.router)
    return app


async def _machine_principal() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|user_123",
        email="service-user",
        tenant_name="tenant-a",
        name="syncly-api",
        principal_type="machine",
        auth0_client_id="syncly-api-client",
        token_subject="syncly-api-client@clients",
    )


def _scheduled_task_payload() -> dict[str, str]:
    return {
        "tenantName": "tenant-a",
        "conversationId": "conv_123",
        "scheduledTaskId": "sched_123",
        "requestedByUserId": "auth0|user_123",
        "executionKey": "sched_123:2026-03-07T10:00:00Z",
        "taskName": "Follow up",
        "instructions": "Review the account and send an update.",
        "scheduledFor": "2026-03-07T10:00:00Z",
        "scheduleKind": "RECURRING",
        "schedule": "0 9 * * 1-5",
        "timezone": "America/New_York",
    }


def _journey_chat_payload() -> dict[str, object]:
    return {
        "journeyUuid": "journey_123",
        "journeyName": "Customer Follow-up",
        "journeyVersion": 7,
        "instanceUuid": "instance_123",
        "tenantName": "tenant-a",
        "requestedByUserId": "auth0|user_123",
        "triggeredByUserId": "auth0|trigger_123",
        "triggerType": "automation",
        "entryTriggerId": 99,
        "nodeId": 1,
        "nodeKey": "agentflow_chat",
        "nodeLabel": "AgentFlow Chat",
        "context": {
            "primary_object": {
                "kind": "contact",
                "id": "003123",
                "name": "Ada <Lovelace>",
                "account_id": "001123",
                "account_name": "Acme & Co",
                "properties": {
                    "owner_user_id": "005123",
                    "owner_name": "Jane Owner",
                    "owner_email": "jane@example.com",
                    "email": "ada@example.com",
                    "title": "CTO",
                },
            }
        },
        "config": {"prompt_template": "Write a follow-up for {{primary_object.name}}"},
        "correlationId": "corr_123",
    }


def test_execute_scheduled_task_returns_already_processed_when_execution_exists():
    app = _build_test_app()
    app.dependency_overrides[journey_webhook.get_current_principal] = _machine_principal
    client = TestClient(app)

    mock_db = SimpleNamespace(
        get_parts_by_call_id=AsyncMock(
            return_value=[
                SimpleNamespace(id="agent_part_1", status="completed", part_type="agent_text", extra_metadata=None)
            ]
        )
    )

    with (
        patch.object(
            journey_webhook.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=SimpleNamespace(agent_id="agent_123")),
        ),
        patch.object(
            journey_webhook,
            "get_database",
            new=AsyncMock(return_value=mock_db),
        ),
        patch.object(
            journey_webhook.ConversationService,
            "add_user_message_part",
            new=AsyncMock(),
        ) as add_user_message_part_mock,
    ):
        response = client.post(
            "/internal/journey/scheduled-task",
            json=_scheduled_task_payload(),
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["result"]["already_processed"] is True
    add_user_message_part_mock.assert_not_awaited()


def test_execute_scheduled_task_runs_agent_with_hidden_seed_part():
    app = _build_test_app()
    app.dependency_overrides[journey_webhook.get_current_principal] = _machine_principal
    client = TestClient(app)

    async def _empty_stream():
        if False:
            yield None

    fake_agent = SimpleNamespace(run=Mock(return_value=_empty_stream()))
    mock_db = SimpleNamespace(get_parts_by_call_id=AsyncMock(return_value=[]))

    with (
        patch.object(
            journey_webhook.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=SimpleNamespace(agent_id="agent_123")),
        ),
        patch.object(
            journey_webhook,
            "get_database",
            new=AsyncMock(return_value=mock_db),
        ),
        patch.object(
            journey_webhook.ConversationService,
            "reserve_seq_block",
            new=AsyncMock(return_value=42),
        ),
        patch.object(
            journey_webhook.ConversationService,
            "add_user_message_part",
            new=AsyncMock(),
        ) as add_user_message_part_mock,
        patch(
            "framework.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=fake_agent),
        ),
        patch(
            "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
            new=AsyncMock(return_value=(["history"], [41])),
        ),
    ):
        response = client.post(
            "/internal/journey/scheduled-task",
            json=_scheduled_task_payload(),
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["result"]["already_processed"] is False
    assert payload["result"]["call_id"].startswith("scheduled_task_")
    assert payload["result"]["seed_part_id"].startswith("msg_schedtask_")

    add_user_message_part_mock.assert_awaited_once()
    kwargs = add_user_message_part_mock.await_args.kwargs
    assert kwargs["conversation_id"] == "conv_123"
    assert kwargs["seq"] == 42
    assert kwargs["extra_metadata"]["ui_hidden"] is True
    assert kwargs["extra_metadata"]["trigger_type"] == "scheduled_task"
    assert kwargs["extra_metadata"]["scheduled_task_id"] == "sched_123"

    fake_agent.run.assert_called_once()
    run_kwargs = fake_agent.run.call_args.kwargs
    assert run_kwargs["conversation_id"] == "conv_123"
    assert run_kwargs["call_id"].startswith("scheduled_task_")
    assert run_kwargs["message_id"].startswith("msg_schedtask_")
    assert run_kwargs["conversation_history"] == ["history"]
    assert run_kwargs["conversation_history_seq_map"] == [41]
    assert run_kwargs["history_preloaded"] is True


def test_execute_scheduled_task_rejects_payload_tenant_mismatch():
    app = _build_test_app()
    app.dependency_overrides[journey_webhook.get_current_principal] = _machine_principal
    client = TestClient(app)

    payload = _scheduled_task_payload()
    payload["tenantName"] = "tenant-b"

    response = client.post("/internal/journey/scheduled-task", json=payload)

    assert response.status_code == 403
    assert response.json() == {"detail": "Payload tenantName must match authenticated tenant context."}


def test_build_journey_request_context_includes_unknown_primary_object_kind_safely():
    payload = _journey_chat_payload()
    payload["context"]["primary_object"]["kind"] = "legacy"
    payload["context"]["primary_object"]["type"] = "custom_event"
    secret_value = "sk-" + "testsecretsecretsecret"
    payload["context"]["primary_object"]["properties"]["api_key"] = secret_value

    request_context = journey_webhook._build_journey_request_context(journey_webhook.NodeExecutionPayload(**payload))

    block = request_context["runtime_prompt_blocks"]["automation_context"]
    assert "<automation_context>" in block
    assert '<primary_object kind="legacy" type="custom_event" id="003123" name="Ada &lt;Lovelace&gt;"' in block
    assert "[REDACTED]" in block
    assert secret_value not in block


def test_build_journey_request_context_includes_meeting_transcript_ref():
    payload = _journey_chat_payload()
    payload["context"]["primary_object"] = {
        "kind": "meeting",
        "type": "events",
        "id": "mtg_123",
        "name": "Sprint Review",
        "account_id": "001123",
        "account_name": "Acme & Co",
        "properties": {
            "owner_user_id": "005123",
            "owner_name": "Jane Owner",
            "owner_email": "jane@example.com",
            "statusCode": "done",
            "transcriptId": "tr_123",
            "botId": "bot_123",
            "webhookEvent": "transcript.done",
        },
    }

    request_context = journey_webhook._build_journey_request_context(journey_webhook.NodeExecutionPayload(**payload))

    block = request_context["runtime_prompt_blocks"]["automation_context"]
    assert '<primary_object kind="meeting" type="events" id="mtg_123" name="Sprint Review">' in block
    assert '<account id="001123" name="Acme &amp; Co"/>' in block
    assert '<owner id="005123" name="Jane Owner" email="jane@example.com"/>' in block
    assert (
        '<transcript_ref status="done" transcript_id="tr_123" bot_id="bot_123" webhook_event="transcript.done">'
    ) in block
    assert "use the meeting id with transcript tools" in block


def test_build_journey_request_context_includes_inline_meeting_transcript_when_supplied():
    payload = _journey_chat_payload()
    payload["context"]["primary_object"] = {
        "kind": "meeting",
        "type": "meetings",
        "id": "mtg_456",
        "name": "Renewal Call",
        "account_id": "",
        "account_name": "",
        "properties": {
            "statusCode": "done",
            "transcript": "Sam: Send <proposal> by Friday.",
        },
    }

    request_context = journey_webhook._build_journey_request_context(journey_webhook.NodeExecutionPayload(**payload))

    block = request_context["runtime_prompt_blocks"]["automation_context"]
    assert '<primary_object kind="meeting" type="meetings" id="mtg_456" name="Renewal Call">' in block
    assert '<transcript status="done">Sam: Send &lt;proposal&gt; by Friday.</transcript>' in block


def test_build_journey_request_context_includes_trigger_related_and_additional_context():
    payload = _journey_chat_payload()
    payload["context"]["triggerContext"] = {
        "eventType": "meeting_transcript_ready",
        "authorization": "Bearer abcdefghijklmnop",
    }
    payload["context"]["related_objects"] = {
        "agentflow_chat": [
            {
                "assistant_message": "Earlier <answer>",
                "conversation_id": "conv_123",
            }
        ]
    }
    payload["context"]["automation_variables"] = {"priority": "high"}

    request_context = journey_webhook._build_journey_request_context(journey_webhook.NodeExecutionPayload(**payload))

    block = request_context["runtime_prompt_blocks"]["automation_context"]
    assert "<trigger_context>" in block
    assert "meeting_transcript_ready" in block
    assert "Bearer abcdefghijklmnop" not in block
    assert "[REDACTED]" in block
    assert "<related_objects>" in block
    assert "Earlier &lt;answer&gt;" in block
    assert "<additional_context>" in block
    assert "priority" in block


def test_build_journey_request_context_respects_context_input_toggles():
    payload = _journey_chat_payload()
    payload["context"]["triggerContext"] = {"eventType": "meeting_transcript_ready"}
    payload["context"]["related_objects"] = {"agentflow_chat": [{"assistant_message": "Earlier answer"}]}
    payload["context"]["automation_variables"] = {"priority": "high"}
    payload["context"]["primary_object"] = {
        "kind": "meeting",
        "type": "meetings",
        "id": "mtg_456",
        "name": "Renewal Call",
        "properties": {
            "statusCode": "done",
            "transcript": "Sam: Send proposal by Friday.",
            "customField": "Keep me",
        },
    }
    payload["config"]["context_inputs"] = {
        "primary_object_properties": False,
        "transcript": False,
        "trigger_context": False,
        "related_objects": False,
        "additional_context": False,
    }

    request_context = journey_webhook._build_journey_request_context(journey_webhook.NodeExecutionPayload(**payload))

    block = request_context["runtime_prompt_blocks"]["automation_context"]
    assert '<primary_object kind="meeting" type="meetings" id="mtg_456" name="Renewal Call"/>' in block
    assert "<properties>" not in block
    assert "<transcript" not in block
    assert "proposal by Friday" not in block
    assert "<trigger_context>" not in block
    assert "<related_objects>" not in block
    assert "<additional_context>" not in block


def test_build_agent_run_kwargs_omits_empty_selected_tools():
    run_kwargs = journey_webhook._build_agent_run_kwargs(
        {
            "model": "gpt-5.4",
            "selected_tools": [],
            "enable_planning": True,
        }
    )

    assert run_kwargs == {"model": "gpt-5.4", "enable_planning": True}


def test_build_agent_run_kwargs_preserves_nonempty_selected_tools():
    run_kwargs = journey_webhook._build_agent_run_kwargs(
        {
            "selected_tools": [" calendar.search ", "records.search", ""],
            "reasoning_effort": "medium",
        }
    )

    assert run_kwargs == {
        "selected_tools": ["calendar.search", "records.search"],
        "reasoning_effort": "medium",
    }


def test_bind_journey_resource_scopes_treats_empty_lists_as_authoritative():
    with (
        patch.object(journey_webhook, "set_knowledge_bases") as set_knowledge_bases_mock,
        patch.object(journey_webhook, "set_skills") as set_skills_mock,
        patch.object(journey_webhook, "set_artifacts") as set_artifacts_mock,
    ):
        journey_webhook._bind_journey_resource_scopes(
            {
                "knowledge_bases": [],
                "skills": [],
                "artifacts": [],
            }
        )

    set_knowledge_bases_mock.assert_called_once_with([])
    set_skills_mock.assert_called_once_with([])
    set_artifacts_mock.assert_called_once_with([])


def test_extract_configured_response_preferences_normalizes_non_default_options():
    preferences = journey_webhook._extract_configured_response_preferences(
        {"voice": "Friendly", "style": "step_by_step"}
    )

    assert preferences == {
        "voice": "friendly",
        "style": "step-by-step",
        "customInstructions": "",
        "aboutUser": "",
    }
    assert journey_webhook._extract_configured_response_preferences({"voice": "default", "style": "default"}) is None


def test_execute_journey_chat_returns_already_processed_result_with_primary_object():
    app = _build_test_app()
    app.dependency_overrides[journey_webhook.get_current_principal] = _machine_principal
    client = TestClient(app)

    existing_parts = [
        SimpleNamespace(
            conversation_id="conv_123",
            status="completed",
            part_type="user",
            seq=1,
            content="Hidden prompt",
            id="part_user_1",
            extra_metadata={},
        ),
        SimpleNamespace(
            conversation_id="conv_123",
            status="completed",
            part_type="agent_text",
            seq=2,
            content="Assistant answer",
            id="part_agent_1",
            extra_metadata={},
        ),
        SimpleNamespace(
            conversation_id="conv_123",
            status="completed",
            part_type="agent_reasoning",
            seq=3,
            content="Reasoning text",
            id="part_reasoning_1",
            extra_metadata={},
        ),
    ]
    mock_db = SimpleNamespace(get_parts_by_call_id=AsyncMock(return_value=existing_parts))
    fake_registry = SimpleNamespace(
        get_agent_by_name=AsyncMock(return_value=SimpleNamespace(_db_agent_id="agent_main_123"))
    )

    with (
        patch.object(journey_webhook, "get_database", new=AsyncMock(return_value=mock_db)),
        patch.object(journey_webhook, "get_agent_registry", return_value=fake_registry),
    ):
        response = client.post("/internal/journey/chat", json=_journey_chat_payload())

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["result"]["already_processed"] is True
    assert body["result"]["assistant_message"] == "Assistant answer"
    assert body["result"]["assistant_part_id"] == "part_agent_1"
    assert body["result"]["primary_object"] == {
        "kind": "contact",
        "id": "003123",
        "name": "Ada <Lovelace>",
        "account_id": "001123",
        "account_name": "Acme & Co",
    }
    assert "object_type" not in body["result"]
    assert body["updatedContext"]["related_objects"]["agentflow_chat"][0]["conversation_id"] == "conv_123"


def test_execute_journey_chat_passes_primary_object_runtime_block_to_agent_run():
    app = _build_test_app()
    app.dependency_overrides[journey_webhook.get_current_principal] = _machine_principal
    client = TestClient(app)

    async def _empty_stream():
        if False:
            yield None

    fake_main_agent = SimpleNamespace(
        _db_agent_id="agent_main_123",
        resolve_selected_tool_names=Mock(return_value={"calendar.search", "records.search"}),
        run=Mock(return_value=_empty_stream()),
    )
    fake_registry = SimpleNamespace(get_agent_by_name=AsyncMock(return_value=fake_main_agent))
    mock_db = SimpleNamespace(get_parts_by_call_id=AsyncMock(return_value=[]))
    payload = _journey_chat_payload()
    payload["config"] = {
        "prompt_template": "Write a follow-up for {{primary_object.name}}",
        "selected_tools": [" calendar-tool-id ", "records.search", ""],
        "knowledge_bases": ["kb_sales"],
        "skills": ["brand"],
        "artifacts": ["report"],
        "voice": "Friendly",
        "style": "balanced",
        "model": "gpt-5.4",
        "enable_planning": True,
        "verbose": True,
    }
    runtime_call_id = journey_webhook._journey_chat_call_id(payload["correlationId"])

    with (
        patch.object(journey_webhook, "get_database", new=AsyncMock(return_value=mock_db)),
        patch.object(journey_webhook, "get_agent_registry", return_value=fake_registry),
        patch.object(
            journey_webhook.ConversationService,
            "get_or_create_conversation_by_source",
            new=AsyncMock(
                return_value=(
                    SimpleNamespace(id="conv_journey_test", user_id="auth0|user_123"),
                    True,
                )
            ),
        ) as ensure_conversation_mock,
        patch.object(
            journey_webhook.ConversationService,
            "reserve_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch.object(
            journey_webhook.ConversationService,
            "add_user_message_part",
            new=AsyncMock(),
        ),
        patch(
            "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
            new=AsyncMock(return_value=([{"role": "assistant", "content": "Earlier context"}], [9])),
        ),
        patch.object(
            journey_webhook.ConversationService,
            "get_conversation_parts",
            new=AsyncMock(
                return_value=[
                    SimpleNamespace(
                        seq=11,
                        part_type="agent_text",
                        root_call_id=runtime_call_id,
                        content="All set.",
                        id="agent_part_11",
                        extra_metadata={},
                    ),
                    SimpleNamespace(
                        seq=12,
                        part_type="agent_reasoning",
                        root_call_id=runtime_call_id,
                        content="Reasoning details",
                        id="agent_reasoning_12",
                        extra_metadata={},
                    ),
                ]
            ),
        ),
        patch.object(
            journey_webhook,
            "collect_events_to_json",
            new=AsyncMock(return_value=[]),
        ),
        patch.object(journey_webhook, "set_knowledge_bases") as set_knowledge_bases_mock,
        patch.object(journey_webhook, "set_skills") as set_skills_mock,
        patch.object(journey_webhook, "set_artifacts") as set_artifacts_mock,
        patch.object(journey_webhook, "set_personalization") as set_personalization_mock,
        patch.object(journey_webhook, "set_tool_approval_bypass_allowlist") as set_approval_bypass_mock,
    ):
        response = client.post("/internal/journey/chat", json=payload)

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["result"]["assistant_message"] == "All set."
    assert body["result"]["primary_object"]["kind"] == "contact"

    ensure_conversation_mock.assert_awaited_once()
    ensure_kwargs = ensure_conversation_mock.await_args.kwargs
    assert ensure_kwargs["source"] == "journey"
    assert ensure_kwargs["source_id"] == "instance_123"
    assert ensure_kwargs["source_metadata"]["record_type"] == "contact"
    assert ensure_kwargs["source_metadata"]["record_id"] == "003123"
    assert ensure_kwargs["metadata"]["record_type"] == "contact"
    assert ensure_kwargs["metadata"]["record_id"] == "003123"

    fake_main_agent.run.assert_called_once()
    run_kwargs = fake_main_agent.run.call_args.kwargs
    assert run_kwargs["stream"] is False
    assert run_kwargs["conversation_history"] == [{"role": "assistant", "content": "Earlier context"}]
    assert run_kwargs["conversation_history_seq_map"] == [9]
    assert run_kwargs["history_preloaded"] is True
    assert run_kwargs["verbose"] is True
    assert run_kwargs["model"] == "gpt-5.4"
    assert run_kwargs["enable_planning"] is True
    assert run_kwargs["selected_tools"] == ["calendar-tool-id", "records.search"]
    assert run_kwargs["request_context"]["user_company"] == "tenant-a"
    assert "context" not in run_kwargs["request_context"].get("runtime_prompt_blocks", {})
    automation_block = run_kwargs["request_context"]["runtime_prompt_blocks"]["automation_context"]
    assert "<automation_context>" in automation_block
    assert "<workflow" in automation_block
    assert "<primary_object" in automation_block
    assert "Ada &lt;Lovelace&gt;" in automation_block
    set_knowledge_bases_mock.assert_called_once_with(["kb_sales"])
    set_skills_mock.assert_called_once_with(["brand"])
    set_artifacts_mock.assert_called_once_with(["report"])
    fake_main_agent.resolve_selected_tool_names.assert_called_once_with(["calendar-tool-id", "records.search"])
    set_approval_bypass_mock.assert_called_once_with(["calendar.search", "records.search"])
    set_personalization_mock.assert_called_once_with(
        {
            "voice": "friendly",
            "style": "balanced",
            "customInstructions": "",
            "aboutUser": "",
        }
    )
