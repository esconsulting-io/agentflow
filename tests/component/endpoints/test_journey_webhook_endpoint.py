from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.endpoints import journey_webhook
from framework.middleware.auth0_middleware import Auth0User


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


def test_execute_scheduled_task_returns_already_processed_when_execution_exists():
    app = _build_test_app()
    app.dependency_overrides[journey_webhook.get_current_principal] = _machine_principal
    client = TestClient(app)

    mock_db = SimpleNamespace(
        get_parts_by_call_id=AsyncMock(
            return_value=[
                SimpleNamespace(part_id="agent_part_1", status="completed", part_type="agent", extra_metadata=None)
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
            new=AsyncMock(return_value=["history"]),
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


def test_execute_scheduled_task_rejects_payload_tenant_mismatch():
    app = _build_test_app()
    app.dependency_overrides[journey_webhook.get_current_principal] = _machine_principal
    client = TestClient(app)

    payload = _scheduled_task_payload()
    payload["tenantName"] = "tenant-b"

    response = client.post("/internal/journey/scheduled-task", json=payload)

    assert response.status_code == 403
    assert response.json() == {"detail": "Payload tenantName must match authenticated tenant context."}
