import contextlib
import hashlib
from unittest.mock import AsyncMock

import pytest

from agentflow_core import conversation_part_store
from agentflow_core.app import agent_chat_execution, agent_prewarm
from agentflow_core.app.endpoints import chat_preparation as prep_mod
from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.guardrails.execution import GuardrailExecutionPlan
from agentflow_core.knowledge import kb_registry
from agentflow_core.knowledge.knowledge_base import (
    KnowledgeBase as _RealKB,  # noqa: F401
)
from agentflow_core.knowledge_bases.kb_lifecycle import delete_kb_resources
from agentflow_core.llm.embedding_dimensions import EMBEDDING_STORAGE_DIMENSION
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.tools.tool_manager import ToolManager
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tests.fixtures.prompt_blocks import prompt_block_row
from tests.fixtures.root_turn import patch_root_turn_ownership
from tests.fixtures.session_database import SESSION_TENANT
from tests.fixtures.settings import user_settings_fixture


class _DeterministicTestEmbedder:
    """Tiny local embedder for KB context tests.

    The tests below exercise real KB registration/search through pgvector when
    Postgres is available. They should not also require a live embedding
    provider key, so this embedder supplies stable vectors in-process.
    """

    model = DEFAULT_EMBEDDING_MODEL
    effective_model = DEFAULT_EMBEDDING_MODEL
    dimensions = EMBEDDING_STORAGE_DIMENSION
    dimension = EMBEDDING_STORAGE_DIMENSION

    async def prepare_model(self, _tenant_id: str | None) -> str:
        return self.effective_model

    async def initialize(self) -> None:
        return None

    def get_embedding_dimension(self) -> int:
        return self.dimension

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(text) for text in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self._embed(text)

    async def embed_queries(self, queries: list[str]) -> list[list[float] | None]:
        return [self._embed(query) if query and query.strip() else None for query in queries]

    def _embed(self, text: str) -> list[float]:
        slots = [0.0] * self.dimension
        for token in str(text).lower().split():
            digest = hashlib.sha256(token.encode()).digest()
            slots[int.from_bytes(digest[:4], "big") % self.dimension] += 1.0

        norm = sum(value * value for value in slots) ** 0.5
        if norm == 0:
            return [0.0] * self.dimension
        return [value / norm for value in slots]


@pytest.fixture(autouse=True)
def _stub_rehydrated_kb_embeddings(monkeypatch: pytest.MonkeyPatch):
    """Keep DB-rehydrated KB searches on the same local embedding contract."""
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    embedder = _DeterministicTestEmbedder()

    async def _embed_documents(_self, texts: list[str], batch_size: int = 256):  # noqa: ARG001
        return await embedder.embed_documents(texts)

    async def _embed_query(_self, text: str):
        return await embedder.embed_query(text)

    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", _embed_documents)
    monkeypatch.setattr(LiteLLMEmbedder, "embed_query", _embed_query)
    monkeypatch.setattr(LiteLLMEmbedder, "get_embedding_dimension", lambda _self: embedder.dimension)

    async def _prepare_model(_self, _tenant_id: str | None) -> str:
        return DEFAULT_EMBEDDING_MODEL

    monkeypatch.setattr(LiteLLMEmbedder, "prepare_model", _prepare_model)


@contextlib.asynccontextmanager
async def _managed_kb(*, name: str, source_paths: list[str], **kb_kwargs):
    """Register a KB for a single test and tear it down regardless of pass/fail.

    Delegates teardown to ``delete_kb_resources`` — the same helper the API
    endpoint and the cleanup script use, so the test fixture cleanup can
    never drift from production behaviour. Persistence, registration and
    the build run inside the try block so a partial failure (e.g. a timeout
    after some chunks have already been written) still triggers full
    teardown — leaking those partial rows was the symptom this helper
    exists to prevent.
    """
    embedder = kb_kwargs.pop("embedder", _DeterministicTestEmbedder())
    kb = make_knowledge_base(name=name, tenant=SESSION_TENANT, source_paths=source_paths, **kb_kwargs)
    kb._embedder = embedder
    kb._upload_local_source_object = AsyncMock(return_value=f"knowledge_bases/{kb.id}/source")
    try:
        await kb.save_to_database()
        await kb_registry.register(kb, auto_initialize=True)
        await kb.build_or_load()
        yield kb
    finally:
        with contextlib.suppress(Exception):
            await delete_kb_resources(kb)


# Mark all tests in this module
pytestmark = [pytest.mark.usefixtures("requires_database")]

TEST_USER = authenticated_principal_fixture(
    user_id=canonical_test_user_id("test-user"),
    email="prompt.tester@example.com",
    tenant_name=SESSION_TENANT,
    name="Prompt Tester",
)


def _stub_auth_and_conversation(monkeypatch, exec_mod, fake_agent, *, persisted_conversation: bool = False):
    """Supply request identity outside FastAPI; stub storage only for non-persisted cases."""

    async def _fake_init_auth(*, current_user, credentials, agent_id, timings_ms=None):  # noqa: ARG001
        set_full_context_fixture(
            bearer_token=None, tenant_id=SESSION_TENANT, user_id=canonical_test_user_id("test-user")
        )
        return user_settings_fixture(), fake_agent

    async def _fake_resolve_or_create_conversation(
        *,
        requested_conversation_id,
        current_user,
        agent_id,
        title="New Conversation",
        metadata=None,
        origin_type=None,
        origin_id=None,
        origin_metadata=None,
        access_grants=None,
        context_refs=None,
        managed_access_grant_sources=None,
        allow_root_agent_switch=False,
        experiment_id=None,
    ):
        from types import SimpleNamespace

        _ = (
            requested_conversation_id,
            current_user,
            agent_id,
            title,
            metadata,
            origin_type,
            origin_id,
            origin_metadata,
            access_grants,
            context_refs,
            managed_access_grant_sources,
            experiment_id,
            allow_root_agent_switch,
        )
        return exec_mod.ConversationResolveResult(
            was_created=True,
            conversation=SimpleNamespace(
                agent_id=None,
                id=requested_conversation_id or "conv_test",
                title=title,
                origin_type=origin_type,
                origin_metadata=origin_metadata,
                metadata=metadata or {},
            ),
        )

    async def _fake_fetch_user_profile():
        return None

    async def _noop_title_background(*_args, **_kwargs):
        return None

    def _fake_build_request_context(**_kwargs):
        from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext

        return RuntimeContext(memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DIRECT)

    async def _fake_reserve_seq(**_kwargs):
        return 0, None

    async def _fake_resolve_requested_agent_knowledge_base_scope(**kwargs):
        return kwargs.get("requested_kb_ids")

    async def _fake_load_prompt_configs(_user_id):
        return {}

    async def _fake_load_db_prompt_blocks(*_args, **_kwargs):
        return []

    monkeypatch.setattr("agentflow_core.app.agent_chat_execution.init_authenticated_request", _fake_init_auth)
    if not persisted_conversation:
        monkeypatch.setattr(exec_mod, "resolve_or_create_conversation", _fake_resolve_or_create_conversation)
    monkeypatch.setattr(
        "agentflow_core.app.agent_chat_execution.prepare_prompt_guardrails",
        AsyncMock(return_value=GuardrailExecutionPlan()),
    )
    monkeypatch.setattr(exec_mod, "generate_title_background", _noop_title_background)
    monkeypatch.setattr(prep_mod, "fetch_user_profile", _fake_fetch_user_profile)
    monkeypatch.setattr(prep_mod, "build_request_context", _fake_build_request_context)
    monkeypatch.setattr(prep_mod, "load_db_prompt_blocks", _fake_load_db_prompt_blocks)
    monkeypatch.setattr(agent_prewarm, "load_db_prompt_blocks", _fake_load_db_prompt_blocks)
    monkeypatch.setattr(
        "agentflow_core.app.agent_chat_execution.resolve_requested_agent_knowledge_base_scope",
        _fake_resolve_requested_agent_knowledge_base_scope,
    )
    monkeypatch.setattr("agentflow_core.agents.prompt_composition.load_prompt_configs", _fake_load_prompt_configs)
    if persisted_conversation:
        return
    # Stub-only callers have no persisted conversation or root-turn authority.
    # Frozen prompt persistence and withdrawal invalidation are covered by the stored-conversation integration tests.
    monkeypatch.setattr(prep_mod, "core_memory_withdrawal_revision", AsyncMock(return_value="no-withdrawals"))
    monkeypatch.setattr(prep_mod, "load_conversation_system_prompt", AsyncMock(return_value=None))
    monkeypatch.setattr(prep_mod, "prompt_configuration_digest", lambda *_args, **_kwargs: "component-prompt-config")
    monkeypatch.setattr(prep_mod, "reserve_seq_and_persist_user_message", _fake_reserve_seq)
    monkeypatch.setattr(conversation_part_store, "reserve_conversation_part_seq_block", AsyncMock(return_value=0))
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "start_conversation_run", AsyncMock(return_value="run-context"))
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "settle_conversation_run", AsyncMock(return_value=None))
    patch_root_turn_ownership(monkeypatch, exec_mod)


def _stub_attachment_authz_seam(monkeypatch):
    """Stub batch persistence while retaining uploader authorization and context construction.

    Real PostgreSQL grant, partition, snapshot and query-count behavior is owned by
    test_attachment_catalog_reads; these component cases protect the resulting LLM input.
    """
    from types import SimpleNamespace

    from agentflow_core.app.endpoints import attachment_access as authz_mod

    @contextlib.asynccontextmanager
    async def metadata_session():
        yield SimpleNamespace(connection=AsyncMock())

    async def database():
        return SimpleNamespace(async_session_factory=metadata_session)

    async def metadata_batch(file_ids, *, session):
        return {
            file_id: {
                "file_id": file_id,
                "file_type": ".png" if file_id.startswith("55555555") else ".pdf",
                "uploaded_by_user_id": TEST_USER.user_id,
                "conversation_id": None,
                "metadata": {"uploaded_by_user_id": TEST_USER.user_id},
            }
            for file_id in file_ids
        }

    monkeypatch.setattr(authz_mod, "get_database", database)
    monkeypatch.setattr(authz_mod, "get_attachment_metadata_by_ids", metadata_batch)


# Utilities
class FakeAgent:
    def __init__(self, name: str = "TestAgent"):
        self.name = name
        self.role = ExecutionType.AGENT
        self._db_agent_id = "agent-db-id"
        self._config_overrides = {
            "llm_config": {"model": "openai/gpt-5.4-mini", "temperature": 0.2},
            "max_turns": 1,
        }

        self.config = AgentConfig(name=name, **self._config_overrides, keep_messages=30)

        self.tool_manager = ToolManager(name)
        self.last_input = None
        self.last_conversation_history = None
        self.last_request_context = None
        self.last_runtime_kwargs = None

    async def bind_runtime_artifact_types(self, request_context) -> frozenset[str]:
        return frozenset()

    def list_tools(self):
        return []

    def resolve_selected_tool_names(self, selected_tools, *, request_context=None):
        return {"retrieval", "read_kb_document"} if selected_tools is None else set(selected_tools)

    async def run(
        self,
        input: str,
        stream: bool,
        verbose: bool,
        call_id: str,
        conversation_id: str,
        message_id: str,
        conversation_history: list,
        **_kwargs,
    ):
        _ = (verbose, call_id, conversation_id, message_id)
        self.last_input = input
        self.last_conversation_history = conversation_history
        self.last_request_context = _kwargs.get("request_context")
        self.last_runtime_kwargs = _kwargs
        if stream:
            # Yield nothing; endpoint will convert to SSE in streaming mode (not used in tests)
            if False:
                yield None
        else:
            # Non-stream: still an async generator
            if False:
                yield None
        return


@pytest.mark.asyncio
async def test_new_chat_uses_prompt_override_owned_by_the_requested_agent(monkeypatch):
    """A same-named block on another agent must not override this chat's body."""
    from agentflow_core.app import agent_start_service as exec_mod

    fake_agent = FakeAgent()
    _stub_auth_and_conversation(monkeypatch, exec_mod, fake_agent)

    monkeypatch.setattr(
        "agentflow_core.agents.prompt_composition.load_prompt_configs",
        AsyncMock(return_value={"agent-db-id": {"block_ids": ["communication"]}}),
    )
    monkeypatch.setattr(
        prep_mod,
        "load_db_prompt_blocks",
        AsyncMock(
            return_value=[
                prompt_block_row(
                    "communication", body="Requested agent communication rules.", owner_agent_id="agent-db-id"
                ),
                prompt_block_row(
                    "communication", body="Another agent communication rules.", owner_agent_id="other-agent-id"
                ),
            ]
        ),
    )

    async def _fake_collect(gen, **_kwargs):
        async for _ in gen:
            pass
        return []

    monkeypatch.setattr(exec_mod, "collect_events_to_json", _fake_collect)
    monkeypatch.setattr(exec_mod, "build_execution_kwargs", lambda _request, **_kwargs: {})

    response = await agent_chat_execution.start_agent_chat(
        exec_mod.BaseAgentRequest(
            message="Start a new chat.",
            conversation_id="conv-prompt-owner",
            message_id="message-prompt-owner",
            stream=False,
        ),
        id="AnyAgent",
        current_user=TEST_USER,
    )

    assert isinstance(response, dict) and "events" in response
    assert fake_agent.last_request_context is not None
    assert (
        fake_agent.last_request_context.prompt_block_overrides["communication"].body
        == "Requested agent communication rules."
    )


@pytest.fixture
def empty_prompt_block_registry():
    """Start with no registered prompt blocks; restore the process-wide registrations afterwards."""
    from agentflow_core.prompts.block_registry import prompt_block_registry

    registered = prompt_block_registry.snapshot()
    prompt_block_registry.restore({})
    yield
    prompt_block_registry.restore(registered)


@pytest.mark.usefixtures("empty_prompt_block_registry")
@pytest.mark.parametrize("eval_environment", ["generic", None], ids=["fixture-candidate", "judge"])
@pytest.mark.parametrize("scoped_admission", [False, True], ids=["dedup-first", "scoped-first"])
async def test_evaluation_retains_native_owner_without_personal_context(
    monkeypatch, eval_environment, scoped_admission
):
    """Candidate and judge preparation retain the approval owner and avoid private profile and memory reads."""
    from types import SimpleNamespace
    from uuid import uuid4

    from agentflow_core.app import agent_start_service as exec_mod
    from agentflow_core.evals.actor import DEFAULT_EVAL_ACTOR_EMAIL, DEFAULT_EVAL_ACTOR_NAME
    from agentflow_core.evals.context import active_eval_environment, active_eval_tool_catalog
    from agentflow_core.execution.request_preparation import build_request_context
    from agentflow_core.prompts.block_registry import PromptBlockRegistration, prompt_block_registry

    agent = FakeAgent()
    agent.config.memory_policy = MemoryPolicy(archival_auto_recall=True, conversation_auto_recall=True)
    _stub_auth_and_conversation(monkeypatch, exec_mod, agent)
    monkeypatch.setattr(
        "agentflow_core.app.agent_chat_execution.has_runtime_scope_context", lambda _principal: scoped_admission
    )
    monkeypatch.setattr(exec_mod.ConversationService, "list_runs", AsyncMock(return_value=[]))
    init_auth = agent_chat_execution.init_authenticated_request

    async def init_with_private_settings(**kwargs):
        # Hydration includes extension metadata egress; catalog-only scope loses its protected eval routing headers.
        assert active_eval_environment() == eval_environment
        assert active_eval_tool_catalog() == eval_environment
        settings, loaded_agent = await init_auth(**kwargs)
        settings["personalization"] = {"aboutUser": "PRIVATE_PERSONAL_CANARY"}
        settings["capabilities"]["memoryEnabled"] = True
        return settings, loaded_agent

    monkeypatch.setattr(
        "agentflow_core.app.agent_chat_execution.init_authenticated_request", init_with_private_settings
    )
    monkeypatch.setattr(prep_mod, "build_request_context", build_request_context)
    profile = AsyncMock()
    archival = AsyncMock()
    past_conversations = AsyncMock()
    prompt_configs = AsyncMock(return_value={})
    private_enrichment = AsyncMock(return_value="PRIVATE_ENRICHMENT_CANARY")
    prompt_block_registry._register(
        PromptBlockRegistration(name="private_enrichment", agents=[agent.name], builder=private_enrichment)
    )
    private_override = prompt_block_row(
        "private_enrichment",
        type="dynamic",
        id=str(uuid4()),
        body="PRIVATE_OVERRIDDEN_CANARY",
        agents=[agent.name],
        owner_agent_id=agent._db_agent_id,
    )
    monkeypatch.setattr(prep_mod, "load_db_prompt_blocks", AsyncMock(return_value=[private_override]))
    memory_creation = AsyncMock()
    monkeypatch.setattr(exec_mod, "schedule_memory_creation", memory_creation)
    monkeypatch.setattr(prep_mod, "fetch_user_profile", profile)
    monkeypatch.setattr(prep_mod, "auto_recall_archival_memory", archival)
    monkeypatch.setattr(prep_mod, "auto_recall_conversations", past_conversations)
    monkeypatch.setattr("agentflow_core.agents.prompt_composition.load_prompt_configs", prompt_configs)
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "start_conversation_run", AsyncMock(return_value="eval-test-run"))
    monkeypatch.setattr(exec_mod.ConversationService, "find_conversation_by_origin", AsyncMock(return_value=None))
    origin_resolution = AsyncMock(
        return_value=(
            SimpleNamespace(
                agent_id=None,
                id="conv_test",
                title="Evaluation",
                origin_type="experiment",
                origin_metadata={},
                metadata={},
            ),
            True,
        )
    )
    monkeypatch.setattr(exec_mod.ConversationService, "get_or_create_conversation_by_origin", origin_resolution)

    request = exec_mod.BaseAgentRequest(
        message="Inspect this synthetic case",
        message_id=f"eval-persona-{uuid4()}",
        stream=False,
        automated=False,
        client_timezone="Asia/Tokyo",
        session_context={"browser": {"location": "PRIVATE_BROWSER_CANARY"}},
    )
    await agent_chat_execution.execute_agent_chat(
        request=request,
        id=agent._db_agent_id,
        current_user=TEST_USER,
        credentials=None,
        evaluation=agent_chat_execution.EvalChatContext(environment=eval_environment, experiment_id=str(uuid4())),
    )

    context = agent.last_runtime_kwargs["request_context"]
    assert agent.last_runtime_kwargs["user_id"] == TEST_USER.user_id
    assert origin_resolution.call_args.kwargs["owner_user_id"] == exec_mod.EVALUATION_SERVICE_IDENTITY.user_id
    assert request.conversation_access.shares[-1].user_id == TEST_USER.user_id
    assert context.user_name == DEFAULT_EVAL_ACTOR_NAME
    assert context.user_email == DEFAULT_EVAL_ACTOR_EMAIL
    assert context.user_company is None
    assert context.user_title is None
    assert context.user_department is None
    assert context.user_is_manager is False
    assert context.user_timezone == ("America/New_York" if eval_environment else None)
    assert context.personalization is None
    assert context.memory_enabled is False
    assert "private_enrichment" not in context.runtime_prompt_blocks
    assert "private_enrichment" not in context.prompt_block_overrides
    assert all(
        "private_enrichment" not in blocks for blocks in context.context_snapshots.values() if blocks is not None
    )
    assert not request.memory_policy.include_user_core
    assert not request.memory_policy.include_agent_core
    profile.assert_not_called()
    archival.assert_not_called()
    past_conversations.assert_not_called()
    private_enrichment.assert_not_awaited()
    memory_creation.assert_not_called()
    prompt_configs.assert_awaited_once_with(None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("empty_prompt_block_registry")
async def test_direct_custom_agent_chat_uses_own_instructions_and_injects_disclosures_once(monkeypatch):
    """Same-named owned blocks must not leak across agents or repeat after chat preparation."""
    from types import SimpleNamespace
    from uuid import uuid4

    from agentflow_core.agents.sub_agent import SubAgent
    from agentflow_core.app import agent_start_service as exec_mod
    from agentflow_core.models.executable import ExecutionContext
    from agentflow_core.prompts.block_registry import PromptBlockRegistration, PromptContext, prompt_block_registry

    agent = SubAgent(name="TestAgent", llm_service=object())
    agent._db_agent_id = str(uuid4())
    monkeypatch.setattr(agent, "bind_runtime_artifact_types", AsyncMock())
    build_request_context = prep_mod.build_request_context
    _stub_auth_and_conversation(monkeypatch, exec_mod, agent)
    monkeypatch.setattr(prep_mod, "build_request_context", build_request_context)
    settings_service = await prep_mod.get_settings_service()
    monkeypatch.setattr(settings_service, "capture_client_timezone", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(prep_mod, "get_settings_service", AsyncMock(return_value=settings_service))
    set_full_context_fixture(bearer_token=None, tenant_id="contoso", user_id=TEST_USER.user_id)

    async def disclosure():
        return "<qa_disclosure>Current assigned resources</qa_disclosure>"

    observed_timezones: list[str | None] = []

    async def timezone_context(context: PromptContext) -> str:
        observed_timezones.append(context.user_timezone)
        return f"<request_timezone>{context.user_timezone}</request_timezone>"

    prompt_block_registry._register(
        PromptBlockRegistration(name="qa_disclosure", builder=disclosure, configurable=True, no_cache=True)
    )
    prompt_block_registry._register(
        PromptBlockRegistration(name="timezone_context", builder=timezone_context, configurable=True, no_cache=True)
    )
    rows = [
        prompt_block_row(
            "instructions", id=str(uuid4()), body=body, owner_agent_id=owner, description="Agent instructions"
        )
        for owner, body in [(agent._db_agent_id, "Own instructions"), (str(uuid4()), "Other agent instructions")]
    ]
    monkeypatch.setattr(prep_mod, "load_db_prompt_blocks", AsyncMock(return_value=rows))
    monkeypatch.setattr(
        "agentflow_core.agents.prompt_composition.load_prompt_configs",
        AsyncMock(
            return_value={agent._db_agent_id: {"block_ids": ["instructions", "qa_disclosure", "timezone_context"]}}
        ),
    )
    prepared = await prep_mod.prepare_agent_chat_run(
        request=exec_mod.BaseAgentRequest(
            message="Check current settings",
            message_id="message_prompt_ownership",
            stream=False,
            client_timezone="Asia/Tokyo",
            memory_policy=MemoryPolicy(),
        ),
        current_user=TEST_USER,
        agent=agent,
        request_agent_id=agent._db_agent_id,
        agent_db_id=agent._db_agent_id,
        user_settings=user_settings_fixture(),
        allowed_kb_ids=None,
        conversation=SimpleNamespace(agent_id=None, origin_type="agent_chat", origin_metadata={}, metadata={}),
        conversation_id="conv_prompt_ownership",
        prepared_active_goal=SimpleNamespace(duration_ms=None, snapshot=None),
        message_id="message_prompt_ownership",
        is_new_conversation=True,
        origin_type="agent_chat",
    )
    runtime_context = await agent.prepare_request_context(
        prepared.request_context,
        ExecutionContext(call_id="root_prompt_ownership", conversation_id="conv_prompt_ownership"),
    )
    system = agent._build_system_messages(request_context=runtime_context)[0]["content"]

    assert "Own instructions" in system
    assert "Other agent instructions" not in system
    assert system.count("<qa_disclosure>") == 1
    assert "<request_timezone>Asia/Tokyo</request_timezone>" in system
    assert observed_timezones == ["Asia/Tokyo"]


@pytest.mark.asyncio
async def test_text_only_attachments_injected(monkeypatch):
    # Arrange backend dependencies
    from agentflow_core.app import agent_start_service as exec_mod

    fake_agent = FakeAgent()
    _stub_auth_and_conversation(monkeypatch, exec_mod, fake_agent)
    _stub_attachment_authz_seam(monkeypatch)

    # Minimal stubs
    async def _fake_collect(gen, **_kwargs):
        async for _ in gen:
            pass
        return []

    monkeypatch.setattr(exec_mod, "collect_events_to_json", _fake_collect)
    monkeypatch.setattr(
        exec_mod,
        "build_execution_kwargs",
        lambda _request, **_kwargs: {},
    )

    # Attachment content stub
    content_fetch_calls: list[dict[str, object]] = []

    async def fake_get_attachment_content(file_id: str, **_kwargs):
        content_fetch_calls.append(_kwargs)
        return {
            "metadata": {
                "file_id": file_id,
                "original_name": "report.pdf",
                "file_type": ".pdf",
                "file_size": 100,
                "agent_id": "universal",
                "conversation_id": "conv1",
                "uploaded_at": "now",
                "processing_status": "ready",
                "processing_error": None,
                "content_preview_truncated": False,
                "estimated_tokens": 10,
                "summary": "Summary",
                "file_path": "/tmp/report.pdf",
            },
            "content": {
                "text": "PDF content goes here",
                "structured": {},
                "summary": "Summary",
            },
        }

    from agentflow_core.file_inputs import user_content as attach_mod

    monkeypatch.setattr(attach_mod, "get_attachment_content", fake_get_attachment_content)

    # Act
    req = exec_mod.BaseAgentRequest(
        message="Please summarize @[{}]".format("report.pdf"),
        conversation_id="conv1",
        message_id="m1",
        stream=False,
        attachment_ids=["11111111-1111-4111-8111-111111111111"],
    )
    resp = await agent_chat_execution.start_agent_chat(req, id="AnyAgent", current_user=TEST_USER)

    # Assert the agent saw the formatted file content in input
    assert isinstance(resp, dict) and "events" in resp
    assert len(content_fetch_calls) == 1
    assert fake_agent.last_input is not None
    assert "report.pdf" in fake_agent.last_input
    assert "PDF content goes here" in fake_agent.last_input


@pytest.mark.asyncio
async def test_text_only_docx_attachments_injected(monkeypatch):
    # Arrange backend dependencies
    from agentflow_core.app import agent_start_service as exec_mod

    fake_agent = FakeAgent()
    _stub_auth_and_conversation(monkeypatch, exec_mod, fake_agent)
    _stub_attachment_authz_seam(monkeypatch)

    async def _fake_collect(gen, **_kwargs):
        async for _ in gen:
            pass
        return []

    monkeypatch.setattr(exec_mod, "collect_events_to_json", _fake_collect)
    monkeypatch.setattr(
        exec_mod,
        "build_execution_kwargs",
        lambda _request, **_kwargs: {},
    )

    async def fake_get_attachment_content(file_id: str, **_kwargs):
        return {
            "metadata": {
                "file_id": file_id,
                "original_name": "notes.docx",
                "file_type": ".docx",
                "file_size": 200,
                "agent_id": "universal",
                "conversation_id": "conv-docx",
                "uploaded_at": "now",
                "processing_status": "ready",
                "processing_error": None,
                "content_preview_truncated": False,
                "estimated_tokens": 20,
                "summary": "Docx summary",
                "file_path": "/tmp/notes.docx",
            },
            "content": {
                "text": "DOCX text content here",
                "structured": {},
                "summary": "Docx summary",
            },
        }

    from agentflow_core.file_inputs import user_content as attach_mod

    monkeypatch.setattr(attach_mod, "get_attachment_content", fake_get_attachment_content)

    req = exec_mod.BaseAgentRequest(
        message="Please summarize @[{}]".format("notes.docx"),
        conversation_id="conv-docx",
        message_id="m-docx",
        stream=False,
        attachment_ids=["22222222-2222-4222-8222-222222222222"],
    )
    resp = await agent_chat_execution.start_agent_chat(req, id="AnyAgent", current_user=TEST_USER)

    assert isinstance(resp, dict) and "events" in resp
    assert fake_agent.last_input is not None
    # Ensure DOCX text made it into the prompt
    assert "notes.docx" in fake_agent.last_input
    assert "DOCX text content here" in fake_agent.last_input


@pytest.mark.asyncio
async def test_processing_placeholder_injection(monkeypatch):
    from agentflow_core.app import agent_start_service as exec_mod

    fake_agent = FakeAgent()
    _stub_auth_and_conversation(monkeypatch, exec_mod, fake_agent)
    _stub_attachment_authz_seam(monkeypatch)

    async def _fake_collect(gen, **_kwargs):
        async for _ in gen:
            pass
        return []

    monkeypatch.setattr(exec_mod, "collect_events_to_json", _fake_collect)
    monkeypatch.setattr(
        exec_mod,
        "build_execution_kwargs",
        lambda _request, **_kwargs: {},
    )

    async def fake_get_attachment_content(file_id: str, **_kwargs):
        return {
            "metadata": {
                "file_id": file_id,
                "original_name": "big.pdf",
                "file_type": ".pdf",
                "file_size": 50_000_000,
                "agent_id": "universal",
                "conversation_id": "conv-big",
                "uploaded_at": "now",
                "processing_status": "processing",
                "processing_error": None,
                "content_preview_truncated": False,
                "estimated_tokens": 0,
                "summary": "Processing...",
                "file_path": "/tmp/big.pdf",
            },
            "content": {"text": "", "structured": {}, "summary": "Processing..."},
        }

    from agentflow_core.file_inputs import user_content as attach_mod

    monkeypatch.setattr(attach_mod, "get_attachment_content", fake_get_attachment_content)

    req = exec_mod.BaseAgentRequest(
        message="Please process the big file",
        conversation_id="conv-big",
        message_id="m-big",
        stream=False,
        attachment_ids=["33333333-3333-4333-8333-333333333333"],
    )
    resp = await agent_chat_execution.start_agent_chat(req, id="AnyAgent", current_user=TEST_USER)
    assert isinstance(resp, dict) and "events" in resp
    assert fake_agent.last_input is not None
    # A still-processing attachment renders a status marker and a recovery
    # sentence, never the "Processing..." placeholder as document content.
    assert 'status="processing"' in fake_agent.last_input
    assert "Content not yet extracted" in fake_agent.last_input
    assert "Processing..." not in fake_agent.last_input


@pytest.mark.asyncio
async def test_image_attachment_uses_vision_parts(monkeypatch):
    from agentflow_core.app import agent_start_service as exec_mod

    fake_agent = FakeAgent()
    _stub_auth_and_conversation(monkeypatch, exec_mod, fake_agent)
    _stub_attachment_authz_seam(monkeypatch)

    async def _fake_collect(gen, **_kwargs):
        async for _ in gen:
            pass
        return []

    monkeypatch.setattr(exec_mod, "collect_events_to_json", _fake_collect)
    monkeypatch.setattr(
        exec_mod,
        "build_execution_kwargs",
        lambda _request, **_kwargs: {},
    )

    # Image attachment
    content_fetch_calls: list[tuple[str, dict[str, object]]] = []

    async def fake_get_attachment_content(file_id: str, **_kwargs):
        content_fetch_calls.append((file_id, _kwargs))
        return {
            "metadata": {
                "file_id": file_id,
                "original_name": "image.png",
                "file_type": ".png",
                "file_size": 10,
                "agent_id": "universal",
                "conversation_id": "conv4",
                "uploaded_at": "now",
                "processing_status": "ready",
                "processing_error": None,
                "content_preview_truncated": False,
                "estimated_tokens": 1,
                "summary": "Image",
                "file_path": "/tmp/deleted-upload.png",
            },
            "content": {
                "text": "Image content text",
                "structured": {},
                "summary": "Img",
            },
        }

    from agentflow_core.file_inputs import user_content as attach_mod

    monkeypatch.setattr(attach_mod, "get_attachment_content", fake_get_attachment_content)

    req = exec_mod.BaseAgentRequest(
        message="What is in this image?",
        conversation_id="conv4",
        message_id="m4",
        stream=False,
        attachment_ids=["55555555-5555-4555-8555-555555555555"],
        image_detail="high",
    )
    await agent_chat_execution.start_agent_chat(req, id="AnyAgent", current_user=TEST_USER)

    assert len(content_fetch_calls) == 1
    assert content_fetch_calls[0][0] == "55555555-5555-4555-8555-555555555555"
    assert content_fetch_calls[0][1]["tenant"] == SESSION_TENANT
    metadata = content_fetch_calls[0][1]["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["file_type"] == ".png"
    # The agent input carries the image as a reference part; pixels are loaded for each model request.
    assert isinstance(fake_agent.last_input, list)
    assert fake_agent.last_input[0]["type"] == "text"
    assert fake_agent.last_input[1:] == [
        {
            "type": "attachment_image",
            "file_id": "55555555-5555-4555-8555-555555555555",
            "filename": "image.png",
            "detail": "high",
        }
    ]
