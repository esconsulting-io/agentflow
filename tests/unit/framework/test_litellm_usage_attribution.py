"""Cost-attribution fallbacks for the LLM usage recorder.

The recorder reads ``agent_name`` from three sources in order:

    1. ``context.agent_name`` (direct attribute)
    2. ``context.metadata.additional_data['agent_name']``
    3. ``get_agent_name()`` contextvar — set by ``Agent.run`` at turn entry

Without (3), every Agent.run loop using ``ExecutionContext`` (which has no
``agent_name`` attribute) ended up tagged "Unattributed" in the cost
dashboard. These tests pin the fallback chain so a future refactor can't
silently revert it.

Also pins the ``LLMUsageContext`` call sites that attribute LLM calls made
outside an Agent.run turn — conversation title generation must carry its
``conversation_id`` so the by-agent rollup (conversations → agents) can
recover the owning agent.
"""

from __future__ import annotations

import types

import pytest

from config.settings import MAIN_AGENT_NAME
from framework.budget.context import budget_context_scope
from framework.budget.providers import tenant_budget_context
from framework.context.tool_context import (
    clear_context,
    current_auth_principal,
    get_agent_id,
    get_agent_name,
    set_agent_id,
    set_agent_name,
    set_tenant_context,
)
from framework.llm.litellm_service import _resolve_usage_agent_id, _resolve_usage_agent_name
from framework.observability.usage_context import (
    SYSTEM_USAGE_AGENT_NAME,
    LLMUsageContext,
    main_agent_usage_attribution,
    system_usage_attribution,
)
from framework.services import tenant_llm_service
from framework.services.conversation_service import ConversationService
from framework.services.conversation_title_service import ConversationTitleService
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = pytest.mark.unit

AGENT_ID = "8f9e0d1c-2b3a-4c5d-9e6f-7a8b9c0d1e2f"


@pytest.fixture(autouse=True)
def _reset_context():
    clear_context()
    yield
    clear_context()


class _Ctx:
    """Lightweight stand-in for an LLM call context."""

    def __init__(self, *, agent_name=None, metadata=None):
        if agent_name is not None:
            self.agent_name = agent_name
        if metadata is not None:
            self.metadata = metadata


class _Metadata:
    def __init__(self, additional_data):
        self.additional_data = additional_data


def test_resolves_from_direct_context_attribute():
    """When the LLM call's context object carries ``agent_name`` directly
    (e.g. a custom call-site wrapper), that wins over everything else."""
    set_agent_name("RecordsTable")
    resolved = _resolve_usage_agent_name(_Ctx(agent_name="ExplicitName"))
    assert resolved == "ExplicitName"


def test_resolves_from_metadata_additional_data():
    """Some call sites pass the name in ``EventMetadata.additional_data``;
    the recorder should pick that up before falling through."""
    set_agent_name("RecordsTable")
    metadata = _Metadata({"agent_name": "FromMetadata"})
    resolved = _resolve_usage_agent_name(_Ctx(metadata=metadata))
    assert resolved == "FromMetadata"


def test_agent_id_resolves_from_metadata_additional_data():
    """Pin the recorder's metadata fallback for call contexts that carry the
    agent id in ``EventMetadata.additional_data`` rather than a direct attr."""
    set_agent_id("11111111-2222-4333-8444-555555555555")
    metadata = _Metadata({"agent_id": AGENT_ID})
    resolved = _resolve_usage_agent_id(_Ctx(metadata=metadata))
    assert resolved == AGENT_ID


def test_explicit_agent_name_suppresses_inherited_agent_id():
    """A direct name-only attribution context is canonical for platform work.
    It must not half-inherit the request's agent id, or System/name-only rows
    get filed under whichever agent turn spawned the background task."""
    set_agent_id(AGENT_ID)
    set_agent_name("MainAgent")

    ctx = LLMUsageContext(agent_name=SYSTEM_USAGE_AGENT_NAME)

    assert _resolve_usage_agent_id(ctx) is None
    assert _resolve_usage_agent_name(ctx) == SYSTEM_USAGE_AGENT_NAME


def test_metadata_agent_name_suppresses_inherited_agent_id():
    """Metadata-sourced name attribution follows the same contract as direct
    context attributes: an explicit name without an id remains name-only."""
    set_agent_id(AGENT_ID)
    metadata = _Metadata({"agent_name": SYSTEM_USAGE_AGENT_NAME})

    assert _resolve_usage_agent_id(_Ctx(metadata=metadata)) is None
    assert _resolve_usage_agent_name(_Ctx(metadata=metadata)) == SYSTEM_USAGE_AGENT_NAME


def test_falls_back_to_contextvar_when_context_silent():
    """The common Agent.run path passes an ``ExecutionContext`` that has no
    ``agent_name`` attribute. The contextvar set by ``Agent.run`` is the
    only signal available — without this fallback every sub-agent LLM call
    is mis-attributed as ``Unattributed`` on the cost dashboard."""
    set_agent_name("SnowflakeAgent")
    resolved = _resolve_usage_agent_name(_Ctx())
    assert resolved == "SnowflakeAgent"


def test_returns_none_when_nothing_is_set():
    """No context, no metadata, no contextvar — the recorder reports None
    (the dashboard renders ``Unattributed``). This is the genuine
    "unknown" state and shouldn't be papered over."""
    resolved = _resolve_usage_agent_name(_Ctx())
    assert resolved is None


def test_metadata_blank_string_does_not_block_contextvar_fallback():
    """A whitespace-only ``metadata.additional_data['agent_name']`` is not
    a usable name — the resolver should keep searching and land on the
    contextvar instead of returning the blank value."""
    set_agent_name("RecordsTable")
    metadata = _Metadata({"agent_name": "   "})
    resolved = _resolve_usage_agent_name(_Ctx(metadata=metadata))
    assert resolved == "RecordsTable"


def test_llm_usage_context_resolves_through_recorder_chain():
    """``LLMUsageContext`` is the shared call-site idiom for attributing LLM
    calls made outside an Agent.run turn. Its attributes must satisfy the
    exact ``getattr`` reads the usage recorder performs."""
    ctx = LLMUsageContext(agent_id=AGENT_ID, agent_name="MainAgent", conversation_id="conv-1")
    assert _resolve_usage_agent_id(ctx) == AGENT_ID
    assert _resolve_usage_agent_name(ctx) == "MainAgent"
    assert getattr(ctx, "conversation_id", None) == "conv-1"


def test_llm_usage_context_inherits_server_bound_budget_context():
    budget_context = tenant_budget_context("tenant-a")

    with budget_context_scope(budget_context):
        ctx = LLMUsageContext(agent_name=SYSTEM_USAGE_AGENT_NAME)

    assert ctx.budget_context == budget_context


def test_llm_usage_context_inherits_authenticated_principal_budget_context():
    budget_context = tenant_budget_context("tenant-a")
    principal = authenticated_principal_fixture(
        user_id="auth0|alice",
        tenant_name="tenant-a",
        runtime_budget_context=budget_context,
    )
    token = current_auth_principal.set(principal)
    try:
        ctx = LLMUsageContext(agent_name=SYSTEM_USAGE_AGENT_NAME)
    finally:
        current_auth_principal.reset(token)

    assert ctx.budget_context == budget_context


def test_main_agent_attribution_resolves_to_main_agent_and_resets():
    """The serving-agent helper stamps MAIN_AGENT_NAME (clearing any inherited
    agent id) for every LLM call in the block, then restores the prior
    contextvars on exit so the binding never leaks past the entry point."""
    set_agent_id("inherited-id")
    set_agent_name("SnowflakeAgent")
    with main_agent_usage_attribution():
        # context-arg-less call, the common ExecutionContext path
        assert _resolve_usage_agent_name(_Ctx()) == MAIN_AGENT_NAME
        # id is cleared so a name-only row merges into MainAgent via the rollup
        assert _resolve_usage_agent_id(_Ctx()) is None
    assert get_agent_id() == "inherited-id"
    assert get_agent_name() == "SnowflakeAgent"


def test_system_attribution_resolves_to_system_bucket_and_resets():
    """The platform helper stamps the reserved System name (no agent id) so the
    rollup buckets the rows under "System", and restores prior state on exit."""
    set_agent_id("inherited-id")
    set_agent_name("RecordsTable")
    with system_usage_attribution():
        assert _resolve_usage_agent_name(_Ctx()) == SYSTEM_USAGE_AGENT_NAME
        assert _resolve_usage_agent_id(_Ctx()) is None
    assert get_agent_id() == "inherited-id"
    assert get_agent_name() == "RecordsTable"


def test_system_attribution_nests_under_main_agent_and_restores():
    """A System block inside a MainAgent block resolves to System while open,
    then restores the MainAgent binding — proving the helpers compose without
    leaking the inner attribution."""
    with main_agent_usage_attribution():
        with system_usage_attribution():
            assert _resolve_usage_agent_name(_Ctx()) == SYSTEM_USAGE_AGENT_NAME
        assert _resolve_usage_agent_name(_Ctx()) == MAIN_AGENT_NAME


def test_utility_usage_context_falls_back_to_system_without_agent_id():
    """The ``/llm/*`` utility endpoints attribute to the requesting agent when
    the client supplies an id, and to the System bucket when it omits one
    (autocomplete, KB-creation helpers) — never "Unattributed"."""
    from app.endpoints.llm import _utility_usage_context

    budget_context = tenant_budget_context("tenant-a")
    with_agent = _utility_usage_context(AGENT_ID, budget_context=budget_context)
    assert _resolve_usage_agent_id(with_agent) == AGENT_ID
    assert _resolve_usage_agent_name(with_agent) is None
    assert with_agent.budget_context == budget_context

    without_agent = _utility_usage_context(None, budget_context=budget_context)
    assert _resolve_usage_agent_id(without_agent) is None
    assert _resolve_usage_agent_name(without_agent) == SYSTEM_USAGE_AGENT_NAME
    assert without_agent.budget_context == budget_context


class _RecordingLLMService:
    """Captures ``create_chat_completion`` kwargs and returns a canned title."""

    def __init__(self, content: str) -> None:
        self.calls: list[dict] = []
        self._content = content

    async def create_chat_completion(self, **kwargs):
        self.calls.append(kwargs)
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=self._content))]
        )


@pytest.fixture
def _title_helper_enabled(monkeypatch):
    class _TenantService:
        async def resolve_helper_model(self, _tenant_id, _helper):
            return types.SimpleNamespace(model="openai/gpt-5.4-mini")

    set_tenant_context("tenant-a")
    monkeypatch.setattr(tenant_llm_service, "get_tenant_llm_service", _TenantService)


@pytest.mark.asyncio
async def test_title_generation_carries_conversation_id_and_call_id_into_usage_context(
    monkeypatch,
    _title_helper_enabled,
):
    """Title generation must carry both rollup and trace join keys."""

    async def _noop_update(conversation_id: str, **kwargs):  # noqa: ARG001
        return None

    async def _no_existing_conversation(conversation_id: str):  # noqa: ARG001
        return None

    monkeypatch.setattr(ConversationService, "update_conversation", staticmethod(_noop_update))
    monkeypatch.setattr(ConversationService, "get_conversation", staticmethod(_no_existing_conversation))

    llm = _RecordingLLMService("Quarterly Revenue Questions")
    service = ConversationTitleService(llm_service=llm)

    message = "What was Q3 revenue?"
    title = await service.generate_title(message, "conv-title-1")

    # The LLM path ran (not the fallback-title path).
    assert title == "Quarterly Revenue Questions"
    assert len(llm.calls) == 1

    ctx = llm.calls[0]["context"]
    assert getattr(ctx, "conversation_id", None) == "conv-title-1"
    # The call_id is per title-generation EVENT: conversation id plus a
    # deterministic digest of the triggering message, so re-titles of the same
    # conversation don't shadow each other on the request-snapshot join.
    import hashlib

    expected_digest = hashlib.sha256(message.encode()).hexdigest()[:12]
    assert getattr(ctx, "call_id", None) == f"title_conv-title-1_{expected_digest}"
    # No agent attribution is claimed — recovery happens via the
    # conversations → agents join in the rollup.
    assert _resolve_usage_agent_id(ctx) is None
    assert _resolve_usage_agent_name(ctx) is None


@pytest.mark.asyncio
async def test_title_generation_call_id_is_unique_per_retitle_event(monkeypatch, _title_helper_enabled):
    """Re-titling the same conversation must NOT reuse one call_id: the snapshot
    read path returns the most recent snapshot for a call_id, so a
    per-conversation key would let each re-title shadow the earlier ones on the
    join. Two different triggering messages for the same conversation must yield
    distinct call_ids; the same message must stay deterministic across retries."""

    async def _noop_update(conversation_id: str, **kwargs):  # noqa: ARG001
        return None

    async def _no_existing_conversation(conversation_id: str):  # noqa: ARG001
        return None

    monkeypatch.setattr(ConversationService, "update_conversation", staticmethod(_noop_update))
    monkeypatch.setattr(ConversationService, "get_conversation", staticmethod(_no_existing_conversation))

    llm = _RecordingLLMService("A Title")
    service = ConversationTitleService(llm_service=llm)

    # Force each call down the generation path (re-titling): otherwise the
    # in-memory title cache populated by the first run would short-circuit the
    # later calls, and we're pinning the per-event call_id, not the dedup cache.
    async def _no_existing_title(conversation_id: str):  # noqa: ARG001
        return None

    monkeypatch.setattr(service, "get_title", _no_existing_title)

    await service.generate_title("What was Q3 revenue?", "conv-shared")
    await service.generate_title("How did marketing spend trend?", "conv-shared")
    # A retry of the first triggering message reproduces its deterministic key.
    await service.generate_title("What was Q3 revenue?", "conv-shared")

    call_ids = [call["context"].call_id for call in llm.calls]
    assert len(call_ids) == 3
    # Distinct messages → distinct call_ids (no shadowing on the snapshot join).
    assert call_ids[0] != call_ids[1]
    # Same message → same deterministic call_id (retry dedups, no spurious row).
    assert call_ids[0] == call_ids[2]
    # Every key stays namespaced to the conversation.
    assert all(cid.startswith("title_conv-shared_") for cid in call_ids)


@pytest.fixture
def _captured_usage_rows(monkeypatch):
    """Capture ``record_llm_usage_event`` calls made by the raw-probe recorders
    and resolve their attribution exactly as the writer does, without touching
    the outbox/DB."""
    from framework.llm import litellm_service

    rows: list[dict] = []

    async def _capture(**kwargs):
        kwargs["resolved_agent_name"] = _resolve_usage_agent_name(kwargs.get("context"))
        kwargs["resolved_agent_id"] = _resolve_usage_agent_id(kwargs.get("context"))
        rows.append(kwargs)

    monkeypatch.setattr(litellm_service, "record_llm_usage_event", _capture)
    return rows


@pytest.fixture
def _probe_budget(monkeypatch):
    from app.endpoints import llm as llm_endpoint

    attempt = types.SimpleNamespace()

    async def _prepare(**_kwargs):
        return attempt

    async def _noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(llm_endpoint, "check_llm_rate_limit", _noop)
    monkeypatch.setattr(llm_endpoint, "prepare_chat_provider_budget_attempt", _prepare)
    monkeypatch.setattr(llm_endpoint, "prepare_provider_budget_attempt_with_reservation", _prepare)
    monkeypatch.setattr(llm_endpoint, "mark_provider_budget_attempt_started", _noop)
    return attempt


@pytest.mark.asyncio
async def test_api_key_chat_test_records_system_usage_row(monkeypatch, _captured_usage_rows, _probe_budget):
    """A successful ``/llm/config/test-key`` chat probe records a usage row in
    the System bucket (agent_name=System, agent_id NULL) — admin connectivity
    work is platform work, not an agent run."""
    from litellm.types.utils import Choices, Message, ModelResponse, Usage

    from app.endpoints import llm as llm_endpoint

    response = ModelResponse(
        model="gpt-5.4-mini",
        choices=[Choices(index=0, message=Message(role="assistant", content="ok"))],
        usage=Usage(prompt_tokens=8, completion_tokens=2, total_tokens=10),
    )

    async def _fake_acompletion(**kwargs):  # noqa: ARG001
        return response

    monkeypatch.setattr(llm_endpoint.litellm, "acompletion", _fake_acompletion)

    await llm_endpoint._test_litellm_api_key_model(
        tenant_id="tenant-1",
        model="gpt-5.4-mini",
        params={"api_key": "sk-probe"},
        budget_context=tenant_budget_context("tenant-1"),
    )

    assert len(_captured_usage_rows) == 1
    row = _captured_usage_rows[0]
    assert row["tenant_id"] == "tenant-1"
    assert row["resolved_agent_name"] == SYSTEM_USAGE_AGENT_NAME
    assert row["resolved_agent_id"] is None
    assert row["success"] is True
    assert row["input_tokens"] == 8
    assert row["output_tokens"] == 2
    assert row["total_cost_usd"] > 0
    # Chat probe must not carry the embedding marker (stays in the by-agent rollup).
    assert row["metadata"]["operation"] == "chat_completion"


@pytest.mark.asyncio
async def test_api_key_chat_test_unpriced_model_fails_before_provider(monkeypatch, _captured_usage_rows, _probe_budget):
    """Hard-stop admission requires a finite price before any probe call."""
    from app.endpoints import llm as llm_endpoint
    from framework.llm.litellm_service import ModelPricingMissingError, _cost_breakdown_with_requested_floor

    unpriced_model = "made-up-provider/totally-unpriced-chat-model-x9"

    # Sanity: confirm the chosen model genuinely has no pricing row, so the
    # recorder's missing-pricing raise is the path under test rather than an
    # accidentally-priced model. With no distinct requested-model fallback the
    # cost helper itself raises ModelPricingMissingError on a token-bearing call.
    with pytest.raises(ModelPricingMissingError):
        _cost_breakdown_with_requested_floor(
            model_name=unpriced_model,
            requested_model_name=unpriced_model,
            input_tokens=8,
            output_tokens=2,
            cached_tokens=0,
            cache_write_tokens=0,
            service_tier=None,
        )

    async def _fake_acompletion(**kwargs):  # noqa: ARG001
        pytest.fail("unpriced provider probe must not be dispatched")

    monkeypatch.setattr(llm_endpoint.litellm, "acompletion", _fake_acompletion)

    async def _unpriced(**_kwargs):
        raise ModelPricingMissingError(unpriced_model)

    monkeypatch.setattr(llm_endpoint, "prepare_chat_provider_budget_attempt", _unpriced)

    with pytest.raises(ModelPricingMissingError):
        await llm_endpoint._test_litellm_api_key_model(
            tenant_id="tenant-1",
            model=unpriced_model,
            params={"api_key": "sk-probe"},
            budget_context=tenant_budget_context("tenant-1"),
        )

    assert _captured_usage_rows == []


@pytest.mark.asyncio
async def test_api_key_embedding_test_records_system_embedding_row(monkeypatch, _captured_usage_rows, _probe_budget):
    """A successful embedding probe records a System-attributed row stamped with
    the ``operation='embedding'`` marker so the by-agent rollup keeps excluding
    it (embeddings stay in totals/by-model only)."""
    from litellm.types.utils import EmbeddingResponse, Usage

    from app.endpoints import llm as llm_endpoint

    response = EmbeddingResponse(
        model="text-embedding-3-small",
        data=[{"embedding": [0.1, 0.2], "index": 0, "object": "embedding"}],
        usage=Usage(prompt_tokens=4, total_tokens=4),
    )

    async def _fake_aembedding(**kwargs):  # noqa: ARG001
        return response

    monkeypatch.setattr(llm_endpoint.litellm, "aembedding", _fake_aembedding)

    await llm_endpoint._test_litellm_api_key_model(
        tenant_id="tenant-1",
        model="text-embedding-3-small",
        params={"api_key": "sk-probe"},
        budget_context=tenant_budget_context("tenant-1"),
    )

    assert len(_captured_usage_rows) == 1
    row = _captured_usage_rows[0]
    assert row["tenant_id"] == "tenant-1"
    assert row["resolved_agent_name"] == SYSTEM_USAGE_AGENT_NAME
    assert row["resolved_agent_id"] is None
    assert row["success"] is True
    assert row["input_tokens"] == 4
    assert row["output_tokens"] == 0
    assert row["metadata"]["operation"] == "embedding"


@pytest.mark.asyncio
async def test_api_key_embedding_test_unpriced_model_fails_before_provider(
    monkeypatch, _captured_usage_rows, _probe_budget
):
    from app.endpoints import llm as llm_endpoint
    from framework.llm.litellm_service import ModelPricingMissingError

    unpriced_model = "made-up-provider/totally-unpriced-embedding-model-x9"

    async def _fake_aembedding(**kwargs):  # noqa: ARG001
        pytest.fail("unpriced provider probe must not be dispatched")

    monkeypatch.setattr(llm_endpoint.litellm, "aembedding", _fake_aembedding)

    with pytest.raises(ModelPricingMissingError):
        await llm_endpoint._test_litellm_api_key_model(
            tenant_id="tenant-1",
            model=unpriced_model,
            params={"api_key": "sk-probe"},
            budget_context=tenant_budget_context("tenant-1"),
        )

    assert _captured_usage_rows == []


@pytest.mark.asyncio
async def test_api_key_test_failure_records_uncertain_usage_row(monkeypatch, _captured_usage_rows, _probe_budget):
    """A failed provider probe retains its reservation as uncertain spend."""
    from app.endpoints import llm as llm_endpoint

    async def _raise(**kwargs):  # noqa: ARG001
        raise llm_endpoint.litellm.exceptions.AuthenticationError(
            message="bad key", llm_provider="openai", model="gpt-5.4-mini"
        )

    monkeypatch.setattr(llm_endpoint.litellm, "acompletion", _raise)

    with pytest.raises(llm_endpoint.litellm.exceptions.AuthenticationError):
        await llm_endpoint._test_litellm_api_key_model(
            tenant_id="tenant-1",
            model="gpt-5.4-mini",
            params={"api_key": "sk-bad"},
            budget_context=tenant_budget_context("tenant-1"),
        )

    assert len(_captured_usage_rows) == 1
    assert _captured_usage_rows[0]["success"] is False
    assert _captured_usage_rows[0]["metadata"]["operation"] == "chat_probe"
