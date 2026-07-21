"""Tests for entity resolver registration contracts."""

from __future__ import annotations

import pytest

from framework.context import entity_resolvers


class _AvailabilityDb:
    def __init__(self, availability: dict[str, bool] | None = None):
        self.availability = availability or {}

    async def list_db_mention_type_availability(self) -> dict[str, bool]:
        return self.availability


@pytest.fixture(autouse=True)
def _isolate_resolvers():
    snapshot = dict(entity_resolvers._resolvers)
    entity_resolvers._resolvers.clear()
    yield
    entity_resolvers._resolvers.clear()
    entity_resolvers._resolvers.update(snapshot)


def test_entity_resolver_requires_async_function():
    with pytest.raises(TypeError, match="async function"):

        @entity_resolvers.entity_resolver("crm")
        def resolve_sync(refs: list[dict]):
            return refs


def test_duplicate_entity_resolver_fails_loudly():
    @entity_resolvers.entity_resolver("crm")
    async def resolve_first(refs: list[dict]):
        return refs

    with pytest.raises(ValueError, match="Duplicate @entity_resolver"):

        @entity_resolvers.entity_resolver("crm")
        async def resolve_second(refs: list[dict]):
            return refs


def test_extension_entity_resolver_discovery_is_idempotent(tmp_path, monkeypatch):
    content_root = tmp_path / "content"
    resolver_root = content_root / "entity_resolvers"
    resolver_root.mkdir(parents=True)
    (resolver_root / "custom.py").write_text(
        "from framework.context.entity_resolvers import entity_resolver\n\n"
        "@entity_resolver('custom')\n"
        "async def resolve(refs):\n"
        "    return refs\n",
        encoding="utf-8",
    )

    from framework import content_paths
    from framework.context.discovery import import_context_modules

    monkeypatch.setattr(content_paths, "AGENTFLOW_EXTENSION_CONTENT_PATHS", [str(content_root)])

    first = import_context_modules()
    second = import_context_modules()

    assert not first.failed_modules
    assert not second.failed_modules
    assert "custom" in entity_resolvers._resolvers


def test_external_entity_resolver_module_name_is_stable(tmp_path):
    from framework.context.discovery import _external_resolver_module_name

    resolver_path = tmp_path / "custom.py"
    resolver_path.write_text("", encoding="utf-8")

    assert _external_resolver_module_name(resolver_path) == _external_resolver_module_name(resolver_path)


@pytest.mark.asyncio
async def test_dynamic_mentions_with_distinct_metadata_are_not_collapsed():
    """Same dynamic id but different metadata must resolve as distinct refs."""
    received: list[list[dict]] = []

    @entity_resolvers.entity_resolver("dynamic")
    async def resolve_dynamic(refs: list[dict]):
        received.append(refs)
        return refs

    refs = [
        {"ref_system": "dynamic", "ref_type": "mention", "ref_id": "abc", "metadata": {"period": "Q1"}},
        {"ref_system": "dynamic", "ref_type": "mention", "ref_id": "abc", "metadata": {"period": "Q2"}},
    ]

    await entity_resolvers.resolve_entities(refs, db=_AvailabilityDb())

    assert received, "dynamic resolver should have been invoked"
    assert len(received[0]) == 2, "distinct-metadata dynamic mentions must not be deduped away"


@pytest.mark.asyncio
async def test_dynamic_mentions_with_identical_metadata_are_deduped():
    received: list[list[dict]] = []

    @entity_resolvers.entity_resolver("dynamic")
    async def resolve_dynamic(refs: list[dict]):
        received.append(refs)
        return refs

    refs = [
        {"ref_system": "dynamic", "ref_type": "mention", "ref_id": "abc", "metadata": {"period": "Q1"}},
        {"ref_system": "dynamic", "ref_type": "mention", "ref_id": "abc", "metadata": {"period": "Q1"}},
    ]

    await entity_resolvers.resolve_entities(refs, db=_AvailabilityDb())

    assert received
    assert len(received[0]) == 1, "identical dynamic mentions must still dedupe"


@pytest.mark.asyncio
async def test_slack_entity_resolution_preserves_global_25_ref_cap():
    received: list[list[dict]] = []

    @entity_resolvers.entity_resolver("slack")
    async def resolve_slack(refs: list[dict]):
        received.append(refs)
        return refs

    refs = [
        {"ref_system": "slack", "ref_type": "channel", "ref_id": f"C{index:03d}"}
        for index in range(entity_resolvers.MAX_CONTEXT_REFS + 5)
    ]

    resolved = await entity_resolvers.resolve_entities(refs, db=_AvailabilityDb())

    expected_ids = [f"C{index:03d}" for index in range(entity_resolvers.MAX_CONTEXT_REFS)]
    assert [ref["ref_id"] for ref in received[0]] == expected_ids
    assert [ref["ref_id"] for ref in resolved] == expected_ids


@pytest.mark.asyncio
async def test_disabled_builtin_mentions_are_not_resolved():
    called = False

    @entity_resolvers.entity_resolver("knowledge_base")
    async def resolver(_refs: list[dict]):
        nonlocal called
        called = True
        return []

    await entity_resolvers.resolve_entities(
        [{"ref_system": "knowledge_base", "ref_type": "knowledge_base", "ref_id": "kb-1"}],
        db=_AvailabilityDb({"knowledge_base": False}),
    )

    assert called is False
