"""Tests for entity resolver registration contracts."""

from __future__ import annotations

import pytest

from framework.context import entity_resolvers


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


def test_customer_entity_resolver_discovery_is_idempotent(tmp_path, monkeypatch):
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

    monkeypatch.setattr(content_paths, "ADDITIONAL_CONTENT_PATHS", [str(content_root)])

    first = import_context_modules()
    second = import_context_modules()

    assert not first.failed_modules
    assert not second.failed_modules
    assert "custom" in entity_resolvers._resolvers


def test_customer_entity_resolver_module_name_is_stable(tmp_path):
    from framework.context.discovery import _customer_resolver_module_name

    resolver_path = tmp_path / "custom.py"
    resolver_path.write_text("", encoding="utf-8")

    assert _customer_resolver_module_name(resolver_path) == _customer_resolver_module_name(resolver_path)
