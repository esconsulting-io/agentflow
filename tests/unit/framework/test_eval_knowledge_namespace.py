"""Private KB reads cannot borrow public/other-generation caches or rebuild indexes."""

from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from framework.evals.context import EvalEnvironmentAttemptBinding, eval_attempt_binding_scope
from framework.evals.knowledge import knowledge_cache_namespace, knowledge_document_table
from framework.extensions.eval_environments import (
    EvalEnvironmentAttemptRequest,
    EvalEnvironmentAttemptResources,
    EvalEnvironmentContribution,
    EvalEnvironmentError,
    EvalEnvironmentKnowledgeSource,
    eval_environment_registry,
)
from framework.knowledge import kb_lookup, kb_registry
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.vectordb.pgvector_db import MISSING_CACHE_FINGERPRINT

pytestmark = [pytest.mark.core, pytest.mark.mock_only]
KB_ID = "00000000-0000-0000-0000-000000000001"


@pytest.fixture
def namespace(tmp_path, monkeypatch):
    root = tmp_path / "private_namespace"
    root.mkdir()
    (root / "ENVIRONMENT.json").write_text("{}")
    monkeypatch.setattr(eval_environment_registry, "_environments", {})
    monkeypatch.setattr(eval_environment_registry, "_datasets", {})
    kb_registry.clear(global_clear=True)
    source = EvalEnvironmentKnowledgeSource(("neutral.md",), "eval_kb_neutral", "a" * 64)
    state = {"source": source}

    async def verify(*_args):
        return None

    async def resolve(request, resources, kb_id):
        assert request == binding.request
        assert resources == binding.resources
        assert kb_id == KB_ID
        return state["source"]

    eval_environment_registry.register(
        EvalEnvironmentContribution(
            name="private_namespace",
            environment_root=root,
            prepare_attempt=lambda _request: None,
            verify_attempt=verify,
            resolve_knowledge_source=resolve,
        )
    )
    binding = EvalEnvironmentAttemptBinding(
        EvalEnvironmentAttemptRequest("private_namespace", "tenant", "owner", "agent", "run", "attempt"),
        EvalEnvironmentAttemptResources((KB_ID,), "lease", 1),
    )
    yield binding, state
    kb_registry.clear(global_clear=True)


async def test_public_and_private_and_next_generation_have_distinct_cache_entries(namespace):
    binding, state = namespace
    public = KnowledgeBase(name="public", description="public")
    public._id = KB_ID
    await kb_registry.register(public, auto_initialize=False)
    private = KnowledgeBase(name="private", description="private")
    private._id = KB_ID
    private._eval_source = state["source"]
    with eval_attempt_binding_scope(binding):
        assert kb_registry.get_by_id(KB_ID) is None
        await kb_registry.register(private, auto_initialize=False)
        assert kb_registry.get_by_id(KB_ID) is private
        next_generation = replace(binding, resources=replace(binding.resources, generation=2))
        with eval_attempt_binding_scope(next_generation):
            assert kb_registry.get_by_id(KB_ID) is None
        assert kb_registry.get_by_id(KB_ID) is private
        await kb_registry.close_current_eval_namespace()
        assert kb_registry.get_by_id(KB_ID) is None
    assert kb_registry.get_by_id(KB_ID) is public


async def test_source_drift_cannot_return_a_prepared_cached_instance(namespace):
    binding, state = namespace
    private = KnowledgeBase(name="private", description="private")
    private._id = KB_ID
    private._eval_source = state["source"]
    with eval_attempt_binding_scope(binding):
        await kb_registry.register(private, auto_initialize=False)
        state["source"] = replace(state["source"], source_digest="b" * 64)
        with pytest.raises(ValueError, match="source changed inside its generation"):
            await kb_lookup._resolve_record(SimpleNamespace(id=KB_ID), load_source=False)


async def test_waiting_loader_rejects_different_source_installed_by_another_loader(namespace, monkeypatch):
    binding, state = namespace
    private = KnowledgeBase(name="private", description="private")
    private._id = KB_ID
    private._eval_source = replace(state["source"], source_digest="b" * 64)

    @asynccontextmanager
    async def competing_loader(_kb_id):
        await kb_registry.register(private, auto_initialize=False)
        yield

    monkeypatch.setattr(kb_lookup, "_single_flight_kb_load", competing_loader)
    with eval_attempt_binding_scope(binding), pytest.raises(ValueError, match="source changed inside its generation"):
        await kb_lookup._resolve_record(SimpleNamespace(id=KB_ID), load_source=False)


async def test_unselected_kb_is_not_loaded_or_resolved_from_public_cache(namespace):
    binding, _ = namespace
    other = "00000000-0000-0000-0000-000000000002"
    with eval_attempt_binding_scope(binding):
        assert await kb_lookup._resolve_record(SimpleNamespace(id=other), load_source=False) is None
        with pytest.raises(EvalEnvironmentError, match="outside the bound eval resources"):
            await knowledge_document_table(other)
        assert await knowledge_document_table(KB_ID) == "eval_kb_neutral"
    assert await knowledge_document_table(KB_ID) == "kb_documents"


async def test_private_legacy_fingerprint_never_backfills_or_rebuilds(namespace):
    _, state = namespace
    writes = []

    class LegacyStore:
        async def document_count(self):
            return 1

        async def cache_fingerprints(self):
            return {MISSING_CACHE_FINGERPRINT}

        async def backfill_cache_fingerprint(self, _fingerprint):
            writes.append("backfilled")
            return 1

    kb = KnowledgeBase(name="private", description="private", source_paths=["neutral.md"])
    kb._eval_source = state["source"]
    kb._vector_db = LegacyStore()
    assert await kb._is_cache_valid() is False
    with pytest.raises(ValueError, match="rebuild is forbidden"):
        await kb.build_or_load(force_rebuild=True)
    assert writes == []


async def test_retained_instance_cannot_read_after_lease_or_generation_changes(namespace):
    binding, state = namespace
    kb = KnowledgeBase(name="private", description="private")
    kb._eval_source = state["source"]
    with eval_attempt_binding_scope(binding):
        kb._eval_namespace = knowledge_cache_namespace()
        await kb._require_eval_read_scope()
        next_generation = replace(binding, resources=replace(binding.resources, generation=2))
        with (
            eval_attempt_binding_scope(next_generation),
            pytest.raises(EvalEnvironmentError, match="outside its bound generation"),
        ):
            await kb.search("neutral query")
    with pytest.raises(EvalEnvironmentError, match="outside its bound generation"):
        await kb.search("neutral query")


async def test_public_instance_cannot_be_used_directly_inside_private_eval(namespace):
    binding, _ = namespace
    kb = KnowledgeBase(name="public", description="public")
    with (
        eval_attempt_binding_scope(binding),
        pytest.raises(EvalEnvironmentError, match="public knowledge instance cannot serve"),
    ):
        await kb.search("neutral query")


@pytest.mark.parametrize("table", ["kb_documents", "unsafe; DROP TABLE kb_documents", "x" * 64])
def test_source_resolver_cannot_select_public_or_unsafe_sql_namespace(table):
    with pytest.raises(EvalEnvironmentError, match="isolated SQL table identifier"):
        EvalEnvironmentKnowledgeSource((), table, "a" * 64)
