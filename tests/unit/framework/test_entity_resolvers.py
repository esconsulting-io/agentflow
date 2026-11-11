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


def test_extension_entity_resolver_discovery_is_idempotent(tmp_path):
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

    from framework.context.discovery import import_context_modules
    from framework.extensions import AgentFlowExtension
    from framework.extensions.registry import LoadedExtension, extension_registry

    snapshot = extension_registry.snapshot()
    extension_registry.register(
        LoadedExtension(
            module_name="custom.extension",
            descriptor=AgentFlowExtension(id="custom", version="1.0.0", content_root=content_root.resolve()),
        )
    )

    try:
        first = import_context_modules()
        second = import_context_modules()
    finally:
        extension_registry.restore(snapshot)

    assert not first.failed_modules
    assert not second.failed_modules
    assert "custom" in entity_resolvers._resolvers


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
        return [
            {
                "system": "slack",
                "type": "channel",
                "ref_id": ref["ref_id"],
                "id": ref["ref_id"],
                "name": "",
                "content": "",
            }
            for ref in refs
        ]

    refs = [
        {"ref_system": "slack", "ref_type": "channel", "ref_id": f"C{index:03d}"}
        for index in range(entity_resolvers.MAX_CONTEXT_REFS + 5)
    ]

    resolved = await entity_resolvers.resolve_entities(refs, db=_AvailabilityDb())

    expected_ids = [f"C{index:03d}" for index in range(entity_resolvers.MAX_CONTEXT_REFS)]
    assert [ref["ref_id"] for ref in received[0]] == expected_ids
    assert [entity.ref_id for entity in resolved.entities] == expected_ids
    # The refs past the cap are reported, not dropped in silence.
    capped = [entry for entry in resolved.unavailable if entry.reason == "cap"]
    assert [entry.id for entry in capped] == [
        f"C{index:03d}" for index in range(entity_resolvers.MAX_CONTEXT_REFS, entity_resolvers.MAX_CONTEXT_REFS + 5)
    ]


@pytest.mark.asyncio
async def test_unavailable_builtin_mentions_are_not_resolved():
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


@pytest.mark.asyncio
async def test_ref_a_resolver_does_not_claim_is_reported_as_not_found():
    """A deleted entity resolves to nothing; the model must be told which ref it was."""

    @entity_resolvers.entity_resolver("slack")
    async def resolve(refs):
        return [
            {"system": "slack", "type": "channel", "ref_id": "C-live", "id": "C-live", "name": "#ops", "content": "x"}
            for ref in refs
            if ref["ref_id"] == "C-live"
        ]

    resolved = await entity_resolvers.resolve_entities(
        [
            {"ref_system": "slack", "ref_type": "channel", "ref_id": "C-live"},
            {"ref_system": "slack", "ref_type": "channel", "ref_id": "C-deleted"},
        ],
        db=_AvailabilityDb(),
    )

    assert [entity.id for entity in resolved.entities] == ["C-live"]
    assert resolved.unavailable == [
        entity_resolvers.UnavailableContextRef(system="slack", type="channel", id="C-deleted", reason="not_found")
    ]


@pytest.mark.asyncio
async def test_malformed_resolver_entity_reports_the_system_refs_as_errors():
    """A resolver entity missing a rendered field is a resolver failure, never a partially rendered mention."""

    @entity_resolvers.entity_resolver("slack")
    async def resolve(refs):
        return [{"system": "slack", "type": "channel", "ref_id": ref["ref_id"], "id": ref["ref_id"]} for ref in refs]

    resolved = await entity_resolvers.resolve_entities(
        [{"ref_system": "slack", "ref_type": "channel", "ref_id": "C-1"}],
        db=_AvailabilityDb(),
    )

    assert resolved.entities == []
    assert resolved.unavailable == [
        entity_resolvers.UnavailableContextRef(system="slack", type="channel", id="C-1", reason="error")
    ]


@pytest.mark.asyncio
async def test_system_without_a_resolver_is_reported_not_dropped():
    """A system with no registered resolver is reported, not dropped."""
    resolved = await entity_resolvers.resolve_entities(
        [{"ref_system": "knowledge_base", "ref_type": "knowledge_base", "ref_id": "kb-1"}],
        db=_AvailabilityDb(),
    )

    assert resolved.entities == []
    assert resolved.unavailable == [
        entity_resolvers.UnavailableContextRef(
            system="knowledge_base", type="knowledge_base", id="kb-1", reason="unsupported"
        )
    ]


@pytest.mark.asyncio
async def test_resolver_failure_reports_every_ref_it_was_given():
    @entity_resolvers.entity_resolver("crm")
    async def resolve(refs):
        raise RuntimeError("GraphQL down")

    resolved = await entity_resolvers.resolve_entities(
        [
            {"ref_system": "crm", "ref_type": "account", "ref_id": "a1"},
            {"ref_system": "crm", "ref_type": "contact", "ref_id": "c1"},
        ],
        db=_AvailabilityDb(),
    )

    assert resolved.entities == []
    assert [entry.reason for entry in resolved.unavailable] == ["error", "error"]
    assert {entry.id for entry in resolved.unavailable} == {"a1", "c1"}


@pytest.mark.asyncio
async def test_unavailable_mention_is_reported_rather_than_skipped_silently():
    resolved = await entity_resolvers.resolve_entities(
        [{"ref_system": "knowledge_base", "ref_type": "knowledge_base", "ref_id": "kb-1"}],
        db=_AvailabilityDb({"knowledge_base": False}),
    )

    assert resolved.entities == []
    assert [entry.reason for entry in resolved.unavailable] == ["unavailable"]
