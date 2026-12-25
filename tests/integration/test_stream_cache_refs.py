"""Cache-ref tags in the streaming middleware, against the real result cache, registries and PostgreSQL.

Every lookup here is the production one: ``ResultCache`` rows, the durable dataset resolver, the cached-tool
registry, and an ``@artifact`` type that names the only tool it accepts while that tool's summarizer is
registered from another module, as extensions do.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
import os
from typing import Any

import pytest

from agentflow_core import conversation_part_store
from agentflow_core.artifacts import artifact
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.defaults import get_artifact_default, register_default
from agentflow_core.artifacts.markers import iter_artifact_markers
from agentflow_core.artifacts.specs import ArtifactContentValidationError
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.context.tool_context import set_tenant_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_database
from agentflow_core.extensions.contributions import extension_contribution_registry, register_streaming_tags
from agentflow_core.streaming.artifact_middleware import INLINE_RESULT_REVISION_UNSUPPORTED, ArtifactMiddleware
from agentflow_core.streaming.artifact_parsers import get_artifact_types, invalidate_artifact_type_caches
from agentflow_core.tools import result_summarizers
from agentflow_core.tools.result_cache import get_result_cache
from tests.fixtures.cache_ref_probe_summarizers import PROBE_TOOL, register_probe_summarizer
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.integration, pytest.mark.database]

PROBE_TYPE = "cache_ref_probe"
_CACHE_REF_TOKENS = [" ref", '="', "cr", "_", "012", "345", "6789ab", '"', " />\n\n", "Done", "."]


def _normalize_probe(data: dict[str, Any]) -> dict[str, Any]:
    return {"normalized": data["raw"]}


@artifact(
    name=PROBE_TYPE,
    label="Cache ref probe",
    icon="article",
    supports_streaming=False,
    cache_ref_normalizer=_normalize_probe,
    cache_ref_sources=(PROBE_TOOL,),
    description="Integration probe for cache-ref artifact resolution.",
    agent=[],
)
def _summarize_probe(content: dict[str, Any]) -> dict[str, Any]:
    """**Probe:** `<cache_ref_probe ref="CACHE_ID" />`."""
    return {"title": "Probe", "normalized": content.get("normalized")}


_PROBE_DEFAULT = get_artifact_default(PROBE_TYPE)
assert _PROBE_DEFAULT is not None


@pytest.fixture
async def probe_artifact(requires_database: str) -> AsyncIterator[None]:  # noqa: ARG001 - prerequisite gate
    # The suite restores the discovered artifact defaults after every test; re-add the probe's own entry
    # and converge the tenant catalog so the probe can be persisted like any shipped artifact type.
    register_default(_PROBE_DEFAULT)
    invalidate_artifact_type_caches()
    # Registered from another module: the probe's own cache_ref_sources, not the registration site, decides.
    register_probe_summarizer()
    set_tenant_context(os.environ["TENANT"])
    try:
        await bootstrap_tenant(await get_database())
        yield
    finally:
        # The cached-tool registry is process-global; leave it as the shipped catalog declares it.
        result_summarizers._REGISTRY.pop(PROBE_TOOL)


@pytest.fixture
async def conversation_id(requires_database: str) -> AsyncIterator[str]:  # noqa: ARG001 - prerequisite gate
    set_tenant_context(os.environ["TENANT"])
    conversation = await ConversationService.create_conversation(title="cache refs")
    try:
        yield conversation.id
    finally:
        await get_result_cache().clear_conversation(conversation.id)
        await ConversationService.delete_conversation(conversation.id)


async def _cache(conversation_id: str, payload: dict[str, Any], *, tool_name: str) -> str:
    encoded = json.dumps(payload)
    call_id = RealTestDataFactory.create_unique_id("call")
    cache_id_ref = await get_result_cache().store_ref(
        conversation_id,
        encoded,
        tool_name=tool_name,
        tool_call_id=call_id,
        ttl_seconds=300,
    )
    cache_id = cache_id_ref.cache_id if cache_id_ref is not None else None
    assert cache_id is not None
    seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation_id, block_size=1)
    await insert_historical_conversation_parts(
        ConversationPartData(
            id=RealTestDataFactory.create_unique_id("part"),
            conversation_id=conversation_id,
            part_type="tool_response",
            seq=seq,
            call_id=call_id,
            tool_name=tool_name,
            status="completed",
            output_data=payload,
            extra_metadata={"cached_tool_result": {"cache_id": cache_id}},
        )
    )
    return cache_id


def _middleware(conversation_id: str) -> ArtifactMiddleware:
    # Every registered type (including the probe artifact) is assigned to the streaming agent under test.
    return ArtifactMiddleware(
        conversation_id,
        RealTestDataFactory.create_unique_id("msg"),
        allowed_artifact_types=frozenset(get_artifact_types()),
    )


def _feedback(middleware: ArtifactMiddleware) -> str:
    feedback = middleware.generation_feedback
    assert feedback is not None, "the middleware accepted a tag it should have fed back"
    return feedback


async def _stream(middleware: ArtifactMiddleware, chunks: list[str]) -> str:
    return "".join([await middleware.process_chunk(chunk) for chunk in chunks]) + await middleware.flush()


@pytest.mark.parametrize(
    "chunks",
    [
        ["Here are the records:\n\n", "<table", ' ref="', "cr_0123456789ab", '"', " />"],
        ['Here are the records:\n\n<table ref="cr_0123456789ab"', " />"],
        ["Here are the records:\n\n", "<table ", "re", 'f="cr_012345', '6789ab" />\n\nTwo accounts', " matched."],
    ],
    ids=["token_deltas", "split_before_self_close", "followed_by_prose"],
)
async def test_view_ref_split_across_deltas_is_resolved_whole_and_never_leaked(conversation_id, chunks):
    middleware = _middleware(conversation_id)

    assert await _stream(middleware, chunks) == "Here are the records:\n\n"
    feedback = _feedback(middleware)
    assert "ref is not a dataset issued in this conversation" in feedback
    assert middleware.rejected_output == '<table ref="cr_0123456789ab" />'
    assert await ArtifactService.get_artifacts_by_conversation(conversation_id) == []


@pytest.mark.parametrize(
    ("tag", "chunks"),
    [
        # Tokenizers split tag names and attributes; ``<table`` is a single token.
        ('chart kind="line"', ["Trend", ":\n\n", "<", "chart", " kind", '="', "line", '"', *_CACHE_REF_TOKENS]),
        ('chart kind="bar"', ["Trend", ":\n\n", "<ch", "art kind", '="bar"', *_CACHE_REF_TOKENS]),
        ('chart kind="donut"', ["Trend", ":\n\n", "<chart", ' kind="', "don", 'ut"', *_CACHE_REF_TOKENS]),
        ("metric", ["Trend", ":\n\n", "<", "met", "ric", *_CACHE_REF_TOKENS]),
        ("table", ["Trend", ":\n\n", "<table", *_CACHE_REF_TOKENS]),
    ],
    ids=["line", "bar", "donut", "metric", "table"],
)
async def test_view_ref_is_held_across_real_token_boundaries(conversation_id, tag, chunks):
    middleware = _middleware(conversation_id)

    assert await _stream(middleware, chunks) == "Trend:\n\n"
    feedback = _feedback(middleware)
    assert "ref is not a dataset issued in this conversation" in feedback
    assert middleware.rejected_output == f'<{tag} ref="cr_0123456789ab" />'
    assert await ArtifactService.get_artifacts_by_conversation(conversation_id) == []


@pytest.mark.parametrize(
    "chunks",
    [["Trend", ":\n\n", "<s", "park", "line"], ["T", "rend", ":\n\n", "<", "spark", "line"]],
    ids=["sparkline_o200k", "sparkline_cl100k"],
)
async def test_sparkline_json_saves_across_real_token_boundaries(conversation_id, chunks):
    await bootstrap_tenant(await get_database())
    tokens = [*chunks, ">", json.dumps({"values": [10, 20]}), "</sparkline>\n\n", "Done", "."]
    middleware = _middleware(conversation_id)
    result = await _stream(middleware, tokens)

    (saved,) = await ArtifactService.get_artifacts_by_conversation(conversation_id)
    assert saved.artifact_type == "sparkline"
    assert saved.content["values"] == [10, 20]
    assert saved.state["stream_status"] == "complete"
    (marker,) = list(iter_artifact_markers(result))
    assert marker["artifact_id"] == saved.id
    assert marker["artifact_type"] == "sparkline"
    assert marker["renderable"] == "true"
    assert result.startswith("Trend:\n\n") and result.endswith("\n\nDone.")
    assert "<sparkline" not in result
    assert middleware.generation_feedback is None


async def test_extension_unbuffered_tag_ref_expands_when_split(conversation_id):
    cache_id = await _cache(conversation_id, {"items": [{"id": "item_1"}]}, tool_name="any_cached_tool")
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_streaming_tags("test.ui", unbuffered_tags=("customer_feed",))
        invalidate_artifact_type_caches()
        chunks = ["Feed:\n", "<customer", "_feed", f' ref="{cache_id}"', " />", " after"]

        result = await _stream(_middleware(conversation_id), chunks)

        assert result == 'Feed:\n<customer_feed>{"items": [{"id": "item_1"}]}</customer_feed> after'
    finally:
        extension_contribution_registry.restore(snapshot)
        invalidate_artifact_type_caches()


async def test_artifact_ref_from_its_own_tool_creates_the_artifact_and_a_ref_tag_cannot_revise_it(  # noqa: ARG001
    conversation_id, probe_artifact
):
    created_id = await _cache(conversation_id, {"raw": "first"}, tool_name=PROBE_TOOL)
    middleware = _middleware(conversation_id)

    output = await _stream(middleware, [f'<{PROBE_TYPE} ref="{created_id}" />'])

    assert middleware.generation_feedback is None
    (probe,) = await ArtifactService.get_artifacts_by_conversation(conversation_id)
    assert f'type="{PROBE_TYPE}" id="{probe.id}"' in output
    assert probe.content == {"normalized": "first"}
    assert probe.state["source_cache_id"] == created_id

    revised_id = await _cache(conversation_id, {"raw": "second"}, tool_name=PROBE_TOOL)
    reviser = _middleware(conversation_id)
    await _stream(reviser, [f'<{PROBE_TYPE} id="{probe.id}" ref="{revised_id}" />'])

    assert reviser.generation_feedback is not None
    assert INLINE_RESULT_REVISION_UNSUPPORTED in reviser.generation_feedback
    unchanged = await ArtifactService.get_artifact(probe.id)
    assert unchanged is not None and unchanged.content == {"normalized": "first"}
    assert len(await ArtifactService.get_artifacts_by_conversation(conversation_id)) == 1


async def test_artifact_ref_from_another_tool_or_a_type_without_sources_is_fed_back(conversation_id, probe_artifact):  # noqa: ARG001
    foreign = await _cache(conversation_id, {"raw": "x"}, tool_name="any_cached_tool")
    for tag, expected in (
        (
            f'<{PROBE_TYPE} ref="{foreign}" />',
            f"displays results of {PROBE_TOOL}, but {foreign} came from any_cached_tool",
        ),
        (f'<report ref="{foreign}" />', "<report> displays results of no tool"),
    ):
        middleware = _middleware(conversation_id)

        # The rejected response is discarded whole; the agent repairs it from the feedback.
        assert await _stream(middleware, [f"Before {tag} after"]) == ""
        assert expected in _feedback(middleware)
    assert await ArtifactService.get_artifacts_by_conversation(conversation_id) == []


def _report_with_chart(spec: dict[str, Any]) -> dict[str, Any]:
    return {"title": "Pipeline", "content": "Summary\n\n```chart\n" + json.dumps(spec) + "\n```"}


async def test_report_chart_blocks_accept_horizontal_only_on_bar_charts(conversation_id):
    rows = [{"label": "Open", "deals": 12}, {"label": "Won", "deals": 8}]
    series = [{"key": "deals", "label": "Deals"}]
    report = await ArtifactService.create_artifact_with_context(
        conversation_id=conversation_id,
        artifact_type="report",
        content=_report_with_chart({"type": "bar", "rows": rows, "series": series, "horizontal": True}),
        created_by_part_id=RealTestDataFactory.create_unique_id("msg"),
    )
    assert '"horizontal": true' in report.content["content"]

    numeric = [{"x": 1, "deals": 12}, {"x": 2, "deals": 8}]
    for spec, message in (
        ({"type": "scatter", "rows": numeric, "series": series, "label_key": "x", "horizontal": True}, "horizontal"),
        ({"type": "bar", "rows": rows, "series": series, "horizontal": "yes"}, "horizontal must be true or false"),
    ):
        with pytest.raises(ArtifactContentValidationError) as rejected:
            await ArtifactService.create_artifact_with_context(
                conversation_id=conversation_id,
                artifact_type="report",
                content=_report_with_chart(spec),
                created_by_part_id=RealTestDataFactory.create_unique_id("msg"),
            )
        assert message in rejected.value.feedback
    assert [a.id for a in await ArtifactService.get_artifacts_by_conversation(conversation_id)] == [report.id]
