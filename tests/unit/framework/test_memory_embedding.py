from __future__ import annotations

import pytest

from framework.memory import embedding

pytestmark = pytest.mark.unit


def test_memory_embedder_stays_on_the_pinned_default_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(embedding, "_embedder", None)

    embedder = embedding.get_memory_embedder()

    assert embedder.model == embedding.DEFAULT_EMBEDDING_MODEL
    assert embedder.resolve_tenant_model_policy is False
