from __future__ import annotations

import pytest

from app.asgi import app

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_knowledge_base_creation_has_one_synchronous_contract_in_openapi() -> None:
    paths = app.openapi()["paths"]

    assert not any(path.startswith("/api/v1/knowledge-base-operations") for path in paths)
    assert "get" not in paths.get("/api/v1/knowledge-bases/capabilities", {})
    for path, success in (("/api/v1/knowledge-bases", "201"), ("/api/v1/knowledge-bases/from-url", "202")):
        create = paths[path]["post"]
        assert success in create["responses"]
        assert all(parameter["name"] != "Idempotency-Key" for parameter in create.get("parameters", []))
    assert "202" not in paths["/api/v1/knowledge-bases"]["post"]["responses"]


def test_all_runtime_kb_loaders_require_active_rows() -> None:
    from framework.knowledge import kb_lookup, knowledge_base as knowledge_base_module
    from framework.knowledge_bases import registry

    sources = [
        kb_lookup.__file__,
        knowledge_base_module.__file__,
        registry.__file__,
    ]
    for source in sources:
        with open(source, encoding="utf-8") as source_file:  # noqa: PTH123
            content = source_file.read()
        assert "is_active" in content
