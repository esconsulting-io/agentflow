from __future__ import annotations

from agentflow_core.app.asgi import app


def test_knowledge_base_creation_has_one_queued_job_contract_in_openapi() -> None:
    paths = app.openapi()["paths"]

    assert not any(path.startswith("/api/v1/knowledge-base-operations") for path in paths)
    assert "get" not in paths.get("/api/v1/knowledge-bases/capabilities", {})
    for path in ("/api/v1/knowledge-bases", "/api/v1/knowledge-bases/from-url"):
        create = paths[path]["post"]
        assert "201" not in create["responses"]
        schema = create["responses"]["202"]["content"]["application/json"]["schema"]
        assert schema["$ref"].endswith("/KnowledgeBaseCreateJobResponse")
        assert all(parameter["name"] != "Idempotency-Key" for parameter in create.get("parameters", []))


def test_all_runtime_kb_loaders_require_active_rows() -> None:
    from agentflow_core.knowledge import catalog as registry, kb_lookup, knowledge_base as knowledge_base_module

    sources = [
        kb_lookup.__file__,
        knowledge_base_module.__file__,
        registry.__file__,
    ]
    for source in sources:
        with open(source, encoding="utf-8") as source_file:  # noqa: PTH123
            content = source_file.read()
        assert "KnowledgeBaseModel.live()" in content or "published_at IS NOT NULL AND archived_at IS NULL" in content
