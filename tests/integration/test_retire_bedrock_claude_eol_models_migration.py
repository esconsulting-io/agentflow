"""Migration 0388 moves saved choices off the end-of-life Bedrock Claude routes onto Bedrock Claude Sonnet 5.5."""

from __future__ import annotations

import binascii
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
import json
import os
import struct
from uuid import uuid4

from aiohttp import web
from alembic import command
from alembic.config import Config
import pytest
import sqlalchemy as sa
from starlette.requests import Request

from app.endpoints.conversations import get_conversation_timeline
from framework.agents._models import RuntimeContextInvariants, TurnState, _RunState
from framework.agents.agent import Agent
from framework.agents.tool_executor import ToolExecutor
from framework.context.message_roles import MessageRole
from framework.context.tool_context import clear_context
from framework.conversation_management.conversation_service import ConversationService
from framework.conversations.history_rebuilder import rebuild
from framework.database.base import ConversationPartData
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.llm.counter_redis import close_llm_counter_redis
from framework.llm.litellm_service import LiteLLMService
from framework.llm.llm_config import LLMGenerationConfig
from framework.llm.model_registry import get_model_spec
from framework.llm.providers import bedrock
from framework.models.agent_models import AgentConfig
from framework.models.call_overrides import LLMCallOverrides
from framework.models.executable import EventType, ExecutionContext
from framework.tenant_models.tenant_llm_service import TenantLLMService, get_tenant_llm_service
from framework.utils.async_tasks import drain_background_tasks
from framework.utils.datetime_utils import utc_now_aware
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tests.fixtures.provider_http import block_external_provider_http  # noqa: F401
from tests.fixtures.session_database import record_provisioned_database
from tests.fixtures.tenant_model_policy import clear_default_council_models

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("block_external_provider_http")]

_BEFORE = "0386_grant_podcast_artifact_from_retired_tool"
_REVISION = "0388_retire_bedrock_claude_eol_models"
HAIKU_35 = "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"
SONNET_37 = "bedrock/anthropic.claude-3-7-sonnet-20250219-v1:0"
SONNET_4 = "bedrock/anthropic.claude-sonnet-4-20250514-v1:0"
SONNET_55 = "bedrock/anthropic.claude-sonnet-5-5"
RETAINED = "openai/gpt-5.4"
_FIXED_TIME = "2026-01-01T00:00:00"

_AGENTS = {
    "haiku-sampled": (
        {"model": HAIKU_35, "temperature": 0.3, "max_tokens": 4000},
        {"model": SONNET_55, "max_tokens": 4000},
    ),
    "sonnet-37-budget": (
        {"model": SONNET_37, "reasoning": {"mode": "budget", "reasoning_budget_tokens": 4096}},
        {"model": SONNET_55},
    ),
    "sonnet-4-effort": (
        {"model": SONNET_4, "reasoning": {"mode": "effort", "effort": "high"}},
        {"model": SONNET_55, "reasoning": {"mode": "effort", "effort": "high"}},
    ),
    "sonnet-4-disabled": ({"model": SONNET_4, "reasoning": {"mode": "disabled"}}, {"model": SONNET_55}),
    "unrelated": ({"model": RETAINED, "max_tokens": 4096}, {"model": RETAINED, "max_tokens": 4096}),
}


def _insert_fixture(connection: sa.Connection) -> None:
    connection.execute(
        sa.text(
            """
            INSERT INTO tenant_config (id, llm_enabled_models, default_model, llm_helper_models)
            VALUES ('00000000-0000-0000-0000-000000000001', CAST(:enabled AS jsonb), :default_model,
                    CAST(:helpers AS jsonb))
            ON CONFLICT (id) DO UPDATE SET
                llm_enabled_models = EXCLUDED.llm_enabled_models,
                default_model = EXCLUDED.default_model,
                llm_helper_models = EXCLUDED.llm_helper_models
            """
        ),
        {
            "enabled": json.dumps([HAIKU_35, SONNET_4, RETAINED]),
            "default_model": SONNET_4,
            "helpers": json.dumps({"conversation_title": HAIKU_35, "autocomplete": RETAINED, "welcome_intro": None}),
        },
    )
    for agent_id, (llm_config, _expected) in _AGENTS.items():
        connection.execute(
            sa.text(
                """
                INSERT INTO agents (id, name, llm_config, is_system_agent, sub_agent_count, voice, style, verbosity,
                                    keep_messages, is_active, created_at, updated_at)
                VALUES (:id, :id, CAST(:llm_config AS json), false, 0, 'default', 'default', 'medium', 5, true,
                        :at, :at)
                """
            ),
            {"id": agent_id, "llm_config": json.dumps(llm_config), "at": _FIXED_TIME},
        )
    connection.execute(
        sa.text(
            """
            INSERT INTO llm_configurations (uuid, provider, key_source, allowed_models, created_by_user_id,
                                            updated_by_user_id)
            VALUES (:uuid, 'bedrock', 'tenant', CAST(:allowed AS jsonb), 'user', 'user')
            """
        ),
        {"uuid": "byo-bedrock", "allowed": json.dumps([SONNET_37])},
    )


def _state(connection: sa.Connection) -> dict[str, object]:
    tenant = connection.execute(
        sa.text(
            "SELECT llm_enabled_models, default_model, llm_helper_models FROM tenant_config "
            "WHERE id = '00000000-0000-0000-0000-000000000001'"
        )
    ).one()
    return {
        "enabled": tenant.llm_enabled_models,
        "default_model": tenant.default_model,
        "helpers": tenant.llm_helper_models,
        "agents": dict(
            connection.execute(
                sa.text("SELECT id, llm_config FROM agents WHERE id = ANY(:ids)"), {"ids": list(_AGENTS)}
            )
            .tuples()
            .all()
        ),
        "byo_allowed": dict(
            connection.execute(sa.text("SELECT uuid, allowed_models FROM llm_configurations")).tuples().all()
        ),
        "fresh_tenant_enabled": connection.execute(
            sa.text(
                "INSERT INTO tenant_config (id) VALUES ('00000000-0000-0000-0000-000000000002') "
                "ON CONFLICT (id) DO UPDATE SET id = EXCLUDED.id RETURNING llm_enabled_models"
            )
        ).scalar_one(),
        "enabled_default": connection.execute(
            sa.text(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_name = 'tenant_config' AND column_name = 'llm_enabled_models'"
            )
        ).scalar_one(),
    }


@contextmanager
def _database_before_revision() -> Iterator[tuple[Config, sa.Engine]]:
    admin_url = sa.make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+psycopg")
    name = f"retire_bedrock_eol_{uuid4().hex}"
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    engine = sa.create_engine(admin_url.set(database=name))
    config = Config("alembic.ini")
    config.attributes["database_url"] = admin_url.set(database=name).render_as_string(hide_password=False)
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
        record_provisioned_database(name)
        command.upgrade(config, _BEFORE)
        yield config, engine
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.dispose()


def test_upgrade_moves_saved_choices_to_bedrock_sonnet_5_5() -> None:
    for retired in (HAIKU_35, SONNET_37, SONNET_4):
        assert get_model_spec(retired) is None
    assert get_model_spec(SONNET_55) is not None
    with _database_before_revision() as (config, engine):
        with engine.begin() as connection:
            _insert_fixture(connection)
        command.upgrade(config, _REVISION)
        with engine.connect() as connection:
            migrated = _state(connection)
        command.downgrade(config, _BEFORE)
        command.upgrade(config, _REVISION)
        with engine.connect() as connection:
            assert _state(connection) == migrated

    assert migrated["enabled"] == [RETAINED, SONNET_55]
    assert migrated["default_model"] == SONNET_55
    assert migrated["helpers"] == {"conversation_title": SONNET_55, "autocomplete": RETAINED, "welcome_intro": None}
    assert migrated["agents"] == {agent_id: expected for agent_id, (_saved, expected) in _AGENTS.items()}
    assert migrated["byo_allowed"] == {"byo-bedrock": [SONNET_55]}
    for retired in (HAIKU_35, SONNET_37, SONNET_4):
        assert f'"{retired}"' not in migrated["enabled_default"]
    assert migrated["enabled_default"].count(f'"{SONNET_55}"') == 1
    # A tenant created after the upgrade gets the replacement from the column default.
    assert SONNET_55 in migrated["fresh_tenant_enabled"]
    TenantLLMService._validate_enabled_model_ids(migrated["fresh_tenant_enabled"])

    for agent_id, llm_config in migrated["agents"].items():
        LLMGenerationConfig.model_validate(AgentConfig(name=agent_id, llm_config=llm_config).llm_config)
    TenantLLMService._validate_enabled_model_ids(migrated["enabled"])
    TenantLLMService._validate_helper_models(migrated["helpers"])


# --- A conversation stored on a retired route loads and continues on the replacement ---------------------------

_RETIRED_BLOCKS = [{"type": "thinking", "thinking": "Compare the two records.", "signature": "sig-sonnet-4"}]
_STUB_USER_ID = "auth0|retired-bedrock-continuation-test"
_TEST_REDIS_URL = os.getenv("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")


def _eventstream_message(event_type: str, payload: dict) -> bytes:
    """One ``application/vnd.amazon.eventstream`` frame, as Bedrock ConverseStream sends it."""

    def header(name: str, value: str) -> bytes:
        name_bytes, value_bytes = name.encode(), value.encode()
        return (
            struct.pack("B", len(name_bytes)) + name_bytes + b"\x07" + struct.pack(">H", len(value_bytes)) + value_bytes
        )

    headers = (
        header(":event-type", event_type)
        + header(":content-type", "application/json")
        + header(":message-type", "event")
    )
    body = json.dumps(payload).encode()
    prelude = struct.pack(">II", 12 + len(headers) + len(body) + 4, len(headers))
    message = prelude + struct.pack(">I", binascii.crc32(prelude)) + headers + body
    return message + struct.pack(">I", binascii.crc32(message))


@asynccontextmanager
async def _bedrock_converse_stream_stub(monkeypatch: pytest.MonkeyPatch, reply: str) -> AsyncIterator[list[dict]]:
    """Serve Bedrock ConverseStream locally; only the provider HTTP is replaced."""
    requests: list[dict] = []

    async def handle(request: web.Request) -> web.StreamResponse:
        requests.append({"path": request.path, "body": await request.json()})
        stream = web.StreamResponse(headers={"Content-Type": "application/vnd.amazon.eventstream"})
        await stream.prepare(request)
        for event_type, payload in (
            ("messageStart", {"role": "assistant"}),
            ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": reply}}),
            ("contentBlockStop", {"contentBlockIndex": 0}),
            ("messageStop", {"stopReason": "end_turn"}),
            ("metadata", {"usage": {"inputTokens": 40, "outputTokens": 4, "totalTokens": 44}, "metrics": {}}),
        ):
            await stream.write(_eventstream_message(event_type, payload))
        return stream

    app = web.Application()
    app.router.add_post("/{tail:.*}", handle)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    # botocore's service-specific endpoint override points the Bedrock runtime client at the local stub.
    monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIATESTRETIREDBEDROCK")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "retired-bedrock-test-secret")
    monkeypatch.setenv("AWS_REGION_NAME", "us-east-1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    # The payer identity comes from AWS STS, which is not the provider under test.
    monkeypatch.setattr(
        "framework.tenant_models.tenant_llm_service.resolve_platform_bedrock_identity",
        lambda region: {
            "auth_mode": "aws_default_chain",
            "aws_region": region,
            "aws_account_id": "111111111111",
            "aws_principal_arn": "arn:aws:sts::111111111111:assumed-role/agentflow/retired-bedrock-test",
            "aws_principal_user_id": "role-id:retired-bedrock-test",
            "aws_access_key_id": "AKIATESTRETIREDBEDROCK",
            "aws_secret_access_key": "retired-bedrock-test-secret",
        },
    )
    # The resolver caches by region. Another turn on this worker may already
    # have resolved us-east-1, and this stub's port lives only for this test.
    bedrock._runtime_endpoint.cache_clear()
    try:
        yield requests
    finally:
        bedrock._runtime_endpoint.cache_clear()
        await runner.cleanup()


def test_upgrade_leaves_stored_turns_and_moves_the_agent_off_the_retired_route() -> None:
    with _database_before_revision() as (config, engine):
        with engine.begin() as connection:
            _insert_fixture(connection)
            connection.execute(
                sa.text(
                    "INSERT INTO conversations (id, title, origin_type, extra_metadata, created_at, updated_at) "
                    "VALUES ('conv-retired', 'Retired', 'user_chat', '{}'::jsonb, :at, :at)"
                ),
                {"at": _FIXED_TIME},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content, call_id, "
                    "root_call_id, started_at, extra_metadata) VALUES ('conv-retired-text', 'conv-retired', "
                    "'agent_text', 2, 'Record 42.', 'root-1', 'root-1', :at, CAST(:extra AS jsonb))"
                ),
                {
                    "at": _FIXED_TIME,
                    "extra": json.dumps(
                        {"thinking_blocks": _RETIRED_BLOCKS, "reasoning_provenance": {"model": SONNET_4}}
                    ),
                },
            )
        command.upgrade(config, _REVISION)
        with engine.connect() as connection:
            stored_extra = connection.execute(
                sa.text("SELECT extra_metadata FROM conversation_parts WHERE id = 'conv-retired-text'")
            ).scalar_one()
            agent_config = connection.execute(
                sa.text("SELECT llm_config FROM agents WHERE id = 'sonnet-4-effort'")
            ).scalar_one()

    # History keeps the model each stored turn ran on; the agent that runs the next turn moved.
    assert stored_extra == {"thinking_blocks": _RETIRED_BLOCKS, "reasoning_provenance": {"model": SONNET_4}}
    agent = AgentConfig(name="sonnet-4-effort", llm_config=agent_config)
    assert agent.llm_config["model"] == SONNET_55


async def test_conversation_stored_on_a_retired_bedrock_model_loads_and_continues_on_the_replacement(
    processing_tenant, funded_processing_tenant, monkeypatch
) -> None:
    """Rows written on a retired route stay readable; the next turn runs on Sonnet 5.5 without the old reasoning."""
    await clear_default_council_models(processing_tenant)
    await get_tenant_llm_service().set_model_availability(
        processing_tenant,
        disabled_providers=[],
        enabled_models=[SONNET_55],
        updated_by=canonical_test_user_id(_STUB_USER_ID),
    )
    await close_llm_counter_redis()
    monkeypatch.setenv("REDIS_URL", _TEST_REDIS_URL)
    monkeypatch.setattr("framework.llm.counter_redis.REDIS_URL", _TEST_REDIS_URL)
    principal = authenticated_principal_fixture(
        user_id=_STUB_USER_ID, tenant_name=processing_tenant, runtime_budget_context=funded_processing_tenant[0]
    )
    set_full_context_fixture(
        bearer_token=None, tenant_id=processing_tenant, user_id=_STUB_USER_ID, auth_principal=principal
    )
    try:
        conversation = await ConversationService.create_conversation(
            owner_user_id=canonical_test_user_id(_STUB_USER_ID)
        )
        started_at = utc_now_aware()
        await insert_historical_conversation_parts(
            ConversationPartData(
                id=f"{conversation.id}-user",
                conversation_id=conversation.id,
                part_type="user",
                seq=1,
                content="Which record is newer?",
                started_at=started_at,
            ),
            ConversationPartData(
                id=f"{conversation.id}-text",
                conversation_id=conversation.id,
                part_type="agent_text",
                seq=2,
                call_id="root-1",
                root_call_id="root-1",
                content="Record 42.",
                started_at=started_at,
                extra_metadata={
                    "final_response": True,
                    "thinking_blocks": _RETIRED_BLOCKS,
                    "reasoning_provenance": {"model": SONNET_4},
                },
            ),
        )

        history = await rebuild(conversation.id)
        assert [message["role"] for message in history if message["role"] != "system"] == ["user", "assistant"]
        timeline = await get_conversation_timeline(
            request=Request({"type": "http", "method": "GET", "path": f"/{conversation.id}/timeline", "headers": []}),
            conversation_id=conversation.id,
            current_user=principal,
            scope="visible",
        )
        assert [message["content"] for message in timeline["messages"]] == ["Which record is newer?", "Record 42."]

        agent = Agent(
            name="RetiredBedrockContinuation",
            llm_service=LiteLLMService(),
            llm_config={"model": SONNET_55, "max_tokens": 4096},
            max_turns=2,
        )

        async def _prepare_run(**kwargs):  # noqa: ANN003
            context: ExecutionContext = kwargs["context"]
            context.conversation_history[:0] = [message for message in history if message["role"] != "system"]
            context.conversation_history.append({"role": MessageRole.USER, "content": kwargs["input"]})
            return _RunState(
                request_context=RuntimeContext(memory_enabled=False, agent_invocation_mode=AgentInvocationMode.DIRECT),
                executor=ToolExecutor(
                    tool_manager=agent.tool_manager,
                    memory_manager=agent.memory_manager,
                    agent_name=agent.name,
                    allowed_tool_names=set(),
                ),
                params=LLMCallOverrides(),
                system_messages=[],
                tools=[],
                injection_invariants=RuntimeContextInvariants(),
                max_turns=2,
                turn_state=TurnState(),
                llmobs_handle=None,
                execution_start=0.0,
            )

        monkeypatch.setattr(agent, "_prepare_run", _prepare_run)
        async with _bedrock_converse_stream_stub(monkeypatch, "Record 43 is newer.") as requests:
            events = [
                event
                async for event in agent.run("And the next one?", stream=True, verbose=True, call_id="retired_bedrock")
            ]
            await drain_background_tasks(timeout=5.0)
    finally:
        clear_context()
        await close_llm_counter_redis()

    assert [event.content for event in events if event.type == EventType.ERROR] == []
    [request] = requests
    assert "anthropic.claude-sonnet-5-5" in request["path"]
    sent = json.dumps(request["body"])
    # The retired model's signed thinking never reaches the replacement.
    assert "sig-sonnet-4" not in sent and "reasoningContent" not in sent
    assert "Record 42." in sent and "And the next one?" in sent
    assert "Record 43 is newer." in "".join(
        event.content for event in events if event.type == EventType.DELTA and isinstance(event.content, str)
    )
