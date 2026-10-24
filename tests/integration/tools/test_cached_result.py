"""Integration tests for ``get_cached_result``.

Exercises all three resolution paths against real PostgreSQL:

1. ``cr_*`` IDs round-trip through the ``ResultCache`` table.
2. ``art_*`` IDs round-trip through the artifact store.
3. Any other value is treated as a ``tool_call_id`` and resolved
   from ``conversation_parts.tool_response.output_data``.

Multi-tenant scoping (call_ids and artifact IDs from one conversation
must not resolve in another) and miss behavior (``ToolError`` rather
than silent fallback) are verified.
"""

import json
import os
import uuid

import pytest

from framework.context.tool_context import clear_context, set_tenant_context
from framework.database.base import ConversationPartData
from framework.database.connection import close_database, get_database, validate_tenant_name
from framework.exceptions import ToolError
from framework.services.artifact_service import ArtifactService
from framework.services.conversation_service import ConversationService
from framework.tools import result_serialization
from framework.tools.result_cache import get_result_cache
from framework.tools.runtime_context import build_tool_runtime_context
from framework.utils.datetime_utils import utc_now_naive
from tools.internal.cached_result import get_cached_result

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL or TENANT not set",
    ),
]


def _env_tenant() -> str:
    return validate_tenant_name(os.environ["TENANT"])


def _encode_payload(payload: dict) -> tuple[str, int]:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    return encoded, len(encoded.encode("utf-8"))


def _runtime(conversation_id: str):
    return build_tool_runtime_context(call_id=f"call_hydrate_{uuid.uuid4().hex}", conversation_id=conversation_id)


@pytest.fixture(autouse=True)
async def _fresh_db_instance():
    await close_database()
    # ``cached_results`` is tenant-scoped: ``ResultCache.store`` skips the
    # write and reads miss without a tenant bound to the execution context.
    set_tenant_context(_env_tenant())
    yield
    clear_context()


@pytest.mark.asyncio
async def test_cr_prefix_round_trips_cached_result():
    payload = {"items": [{"id": 1, "name": "alice"}], "total": 1}
    conv = await ConversationService.create_conversation(
        title="cr round trip",
    )
    conversation_id = conv.id

    try:
        cache = get_result_cache()
        encoded, encoded_byte_length = _encode_payload(payload)
        cache_id = await cache.store(
            conversation_id,
            encoded,
            encoded_byte_length,
            tool_name="list_records",
            tool_call_id="call_list",
            ttl_seconds=300,
        )

        result = await get_cached_result(cache_id, runtime=_runtime(conversation_id))

        assert result == payload
    finally:
        await get_result_cache().clear_conversation(conversation_id)
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_cr_cache_id_does_not_resolve_under_other_tenant():
    """A cache_id stored under tenant A must not resolve under tenant B.

    ``cached_results`` is a single table shared across every tenant. The only
    pre-H14 isolation was conversation_id + a 48-bit cache_id; this asserts
    the tenant predicate so a leaked/guessed cache_id can never cross the
    tenant boundary (audit finding H14).
    """
    tenant_a = _env_tenant()
    tenant_b = f"{tenant_a}_other_{uuid.uuid4().hex[:8]}"
    payload = {"items": [{"id": 1, "secret": "tenant-a-only"}], "total": 1}

    set_tenant_context(tenant_a)
    conv = await ConversationService.create_conversation(title="cr xtenant")
    conversation_id = conv.id
    cache = get_result_cache()
    encoded, encoded_byte_length = _encode_payload(payload)
    cache_id = await cache.store(
        conversation_id,
        encoded,
        encoded_byte_length,
        tool_name="list_records",
        tool_call_id="call_list",
        ttl_seconds=300,
    )
    assert cache_id is not None

    try:
        # Same tenant resolves it.
        assert await cache.get(conversation_id, cache_id) == payload

        # A different tenant, same conversation_id + cache_id: must miss on
        # every read path, and the resolver tool must raise rather than serve.
        set_tenant_context(tenant_b)
        assert await cache.get(conversation_id, cache_id) is None
        assert await cache.get_items(conversation_id, cache_id) is None
        with pytest.raises(ToolError, match=cache_id):
            await get_cached_result(cache_id, runtime=_runtime(conversation_id))

        # Tenant B clearing the conversation must not delete tenant A's row.
        await cache.clear_conversation(conversation_id)
        set_tenant_context(tenant_a)
        assert await cache.get(conversation_id, cache_id) == payload
    finally:
        set_tenant_context(tenant_a)
        await get_result_cache().clear_conversation(conversation_id)
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_store_without_tenant_context_skips_cache():
    """No tenant bound → store skips (returns None) instead of writing an
    unscoped, cross-tenant-resolvable row."""
    clear_context()
    conv_id = f"conv_no_tenant_{uuid.uuid4().hex[:8]}"
    try:
        payload = {"items": [1]}
        encoded, encoded_byte_length = _encode_payload(payload)
        cache_id = await get_result_cache().store(
            conv_id, encoded, encoded_byte_length, tool_name="list_records", tool_call_id="call_list", ttl_seconds=300
        )
        assert cache_id is None
    finally:
        set_tenant_context(_env_tenant())


@pytest.mark.asyncio
async def test_principal_tenant_binding_resolves_cached_result():
    """Principal resolution alone (no ``set_request_tool_context``) must make
    cached-result reads resolve.

    Reproduces the conversations cached-result GET path: those handlers only
    resolve a principal via the auth dependency and never call
    ``set_request_tool_context``. ``_apply_tenant_context`` (the single tenant
    binding point every authenticated principal passes through) must therefore
    bind the tool-context tenant so ``ResultCache.get`` resolves instead of
    failing closed → 404 for every tenant.
    """
    from app.middleware import auth0_middleware

    tenant = _env_tenant()
    payload = {"items": [{"id": 1, "name": "alice"}], "total": 1}

    set_tenant_context(tenant)
    conv = await ConversationService.create_conversation(title="principal bind")
    conversation_id = conv.id
    encoded, encoded_byte_length = _encode_payload(payload)
    cache_id = await get_result_cache().store(
        conversation_id,
        encoded,
        encoded_byte_length,
        tool_name="list_records",
        tool_call_id="call_list",
        items_key="items",
        ttl_seconds=300,
    )
    assert cache_id is not None

    try:
        # Drop all request context, then bind ONLY via the real middleware
        # helper — exactly what a cached-result GET request does (principal
        # resolution, no per-endpoint tool-context setup).
        clear_context()
        assert await get_result_cache().get(conversation_id, cache_id) is None

        auth0_middleware._apply_tenant_context(
            tenant,
            invalid_detail="irrelevant",
        )
        assert await get_result_cache().get(conversation_id, cache_id) == payload
        assert await get_result_cache().get_items(conversation_id, cache_id) == payload["items"]
    finally:
        set_tenant_context(tenant)
        await get_result_cache().clear_conversation(conversation_id)
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_art_prefix_round_trips_artifact():
    base_ts = utc_now_naive()
    artifact_content = {"title": "Quarterly update", "content": "All systems are operating normally."}
    conv = await ConversationService.create_conversation(
        title="art round trip",
    )
    conversation_id = conv.id

    try:
        db = await get_database()
        await db.create_conversation_part(
            ConversationPartData(
                id="p_a1",
                conversation_id=conversation_id,
                part_type="agent_text",
                seq=1,
                call_id="root_1",
                content="drafting report",
                started_at=base_ts,
            )
        )
        artifact = await ArtifactService.create_artifact(
            conversation_id=conversation_id,
            artifact_type="report",
            content=artifact_content,
            created_by_part_id="p_a1",
        )

        result = await get_cached_result(artifact.id, runtime=_runtime(conversation_id))

        assert result == artifact.content
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_call_id_resolves_to_tool_response_output_data():
    base_ts = utc_now_naive()
    output_data = {"hits": [{"text": "first chunk"}, {"text": "second chunk"}]}
    call_id = f"call_search_web_{uuid.uuid4().hex[:8]}"
    conv = await ConversationService.create_conversation(
        title="call_id round trip",
    )
    conversation_id = conv.id

    try:
        db = await get_database()
        await db.create_conversation_part(
            ConversationPartData(
                id="p_u1",
                conversation_id=conversation_id,
                part_type="user",
                seq=1,
                content="search please",
                started_at=base_ts,
            )
        )
        await db.create_conversation_part(
            ConversationPartData(
                id="p_tr1",
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=2,
                call_id=call_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="search_web",
                input_data={"query": "anything"},
                status="running",
                started_at=base_ts,
            )
        )
        await db.create_conversation_part(
            ConversationPartData(
                id="p_tr1_resp",
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=3,
                call_id=call_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="search_web",
                output_data=output_data,
                status="completed",
                started_at=base_ts,
            )
        )

        result = await get_cached_result(call_id, runtime=_runtime(conversation_id))

        assert result == output_data
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_oversized_hydration_rejects_without_mutating_any_persisted_source(monkeypatch):
    monkeypatch.setattr(result_serialization, "HISTORY_RESULT_PREVIEW_CHARS", 300)
    payload = {"content": "x" * 301}
    base_ts = utc_now_naive()
    suffix = uuid.uuid4().hex[:8]
    call_id = f"call_oversized_{suffix}"
    conv = await ConversationService.create_conversation(title="oversized hydration persistence")
    conversation_id = conv.id
    cache = get_result_cache()

    try:
        encoded, encoded_byte_length = _encode_payload(payload)
        cache_id = await cache.store(
            conversation_id,
            encoded,
            encoded_byte_length,
            tool_name="list_records",
            tool_call_id="call_list",
            ttl_seconds=300,
        )
        assert cache_id is not None

        db = await get_database()
        await db.create_conversation_part(
            ConversationPartData(
                id=f"p_a_{suffix}",
                conversation_id=conversation_id,
                part_type="agent_text",
                seq=1,
                call_id="root_1",
                content="created artifact",
                started_at=base_ts,
            )
        )
        artifact = await ArtifactService.create_artifact(
            conversation_id=conversation_id,
            artifact_type="report",
            content=payload,
            created_by_part_id=f"p_a_{suffix}",
        )
        persisted_artifact_content = artifact.content
        await db.create_conversation_part(
            ConversationPartData(
                id=f"p_call_{suffix}",
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=2,
                call_id=call_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="mutating_operation",
                output_data=payload,
                status="completed",
                started_at=base_ts,
            )
        )

        for source_id in (cache_id, artifact.id, call_id):
            with pytest.raises(ToolError) as exc_info:
                await get_cached_result(source_id, runtime=_runtime(conversation_id))
            assert exc_info.value.error_type == "CachedResultTooLarge"
            assert exc_info.value.is_retryable is False

        assert await cache.get(conversation_id, cache_id) == payload
        persisted_artifact = await ArtifactService.get_artifact(artifact.id)
        assert persisted_artifact is not None
        assert persisted_artifact.content == persisted_artifact_content
        persisted_call = await ConversationService.get_execution_response_by_call_id(conversation_id, call_id)
        assert persisted_call is not None
        assert persisted_call.output_data == payload
    finally:
        await cache.clear_conversation(conversation_id)
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_running_call_id_raises_retryable_not_ready_error():
    base_ts = utc_now_naive()
    suffix = uuid.uuid4().hex[:8]
    call_id = f"call_running_{suffix}"
    conv = await ConversationService.create_conversation(title="call_id not ready")
    conversation_id = conv.id

    try:
        db = await get_database()
        await db.create_conversation_part(
            ConversationPartData(
                id=f"p_running_{suffix}",
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=1,
                call_id=call_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="retrieval",
                input_data={"query": "anything"},
                status="running",
                started_at=base_ts,
            )
        )

        with pytest.raises(ToolError) as exc_info:
            await get_cached_result(call_id, runtime=_runtime(conversation_id))

        error = exc_info.value
        assert error.error_type == "ToolResultNotReady"
        assert error.is_retryable is True
        assert error.details == {
            "source": "tool_response",
            "tool_call_id": call_id,
        }
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_call_id_from_other_conversation_raises():
    base_ts = utc_now_naive()
    call_id = f"call_xtenant_{uuid.uuid4().hex[:8]}"

    conv_a = (await ConversationService.create_conversation(title="conv a")).id
    conv_b = (await ConversationService.create_conversation(title="conv b")).id

    try:
        db = await get_database()
        await db.create_conversation_part(
            ConversationPartData(
                id="p_tr_a_resp",
                conversation_id=conv_a,
                part_type="tool_response",
                seq=1,
                call_id=call_id,
                parent_call_id="root_a",
                root_call_id="root_a",
                tool_name="retrieval",
                output_data={"hits": ["a"]},
                status="completed",
                started_at=base_ts,
            )
        )

        with pytest.raises(ToolError, match=call_id):
            await get_cached_result(call_id, runtime=_runtime(conv_b))
    finally:
        await ConversationService.delete_conversation(conv_a)
        await ConversationService.delete_conversation(conv_b)


@pytest.mark.asyncio
async def test_unknown_call_id_raises():
    conv = await ConversationService.create_conversation(
        title="miss",
    )
    conversation_id = conv.id

    try:
        with pytest.raises(ToolError, match="call_does_not_exist"):
            await get_cached_result("call_does_not_exist", runtime=_runtime(conversation_id))
    finally:
        await ConversationService.delete_conversation(conversation_id)
