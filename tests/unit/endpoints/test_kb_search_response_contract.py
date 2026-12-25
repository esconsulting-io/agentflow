from agentflow_core.app.asgi import app
from agentflow_core.app.endpoints.knowledge_bases.response_models import KnowledgeBaseSearchResponse
from agentflow_core.app.endpoints.knowledge_bases.serialization import document_to_chunk
from agentflow_core.knowledge.base import Document


def _schema_for(path: str) -> dict:
    operation = app.openapi()["paths"][path]["post"]
    return operation["responses"]["200"]["content"]["application/json"]["schema"]


def test_single_and_multi_search_openapi_use_the_strict_response_model() -> None:
    single = _schema_for("/api/v1/knowledge-bases/{knowledge_base_id}/search")
    multi = _schema_for("/api/v1/knowledge-bases/search")

    assert single == {"$ref": "#/components/schemas/KnowledgeBaseSearchResponse"}
    assert multi == {"$ref": "#/components/schemas/KnowledgeBaseSearchResponse"}

    components = app.openapi()["components"]["schemas"]
    document_schema = components["KnowledgeBaseSearchDocumentResponse"]
    metadata_schema = components["KnowledgeBaseSearchMetadataResponse"]
    assert "bm25_score" in document_schema["properties"]
    assert metadata_schema["properties"]["score_kind"]["enum"] == [
        "cosine_similarity",
        "bm25",
        "rrf",
    ]
    assert metadata_schema["properties"]["threshold_applied_to"]["enum"] == [
        "all_results",
        "semantic_branch",
        "none",
    ]
    timing_schema = components["KnowledgeBaseSearchTimingResponse"]
    assert timing_schema["properties"]["duration_ms"]["anyOf"] == [{"type": "number"}, {"type": "null"}]
    assert "duration_ms" not in timing_schema["required"]


def test_search_response_model_validates_single_and_multi_shapes() -> None:
    payload = {
        "documents": [
            {
                "id": "chunk-1",
                "content": "answer",
                "metadata": {"source_file": "guide.md", "bm25_score": 0.61},
                "score": 0.0328,
                "score_kind": "rrf",
                "bm25_score": 0.61,
                "rrf_score": 0.0328,
                "source_file": "guide.md",
                "chunk_index": 0,
                "char_count": 6,
                "word_count": 1,
            }
        ],
        "total_results": 1,
        "search_metadata": {
            "query": "answer",
            "search_type": "hybrid",
            "limit": 10,
            "similarity_threshold": 0.1,
            "score_kind": "rrf",
            "threshold_applied_to": "semantic_branch",
            "explanation": "Fused rank; lexical matches can still appear.",
            "fusion_method": "reciprocal_rank_fusion",
            "knowledge_bases_searched": ["Docs"],
            "errors": [],
            "kb_timings": [{"kb_name": "Docs", "result_count": 1}],
            # Evidence-budget flag emitted by multi-KB fusion; the strict
            # model must accept it or every live multi-KB search 500s.
            "truncated": False,
        },
    }

    response = KnowledgeBaseSearchResponse.model_validate(payload)
    assert response.documents[0].bm25_score == 0.61
    assert response.search_metadata.fusion_method == "reciprocal_rank_fusion"
    assert response.search_metadata.truncated is False


def test_document_serialization_drops_internal_top_level_fields_for_strict_response() -> None:
    chunk = document_to_chunk(
        Document(
            id="chunk-1",
            content="answer",
            metadata={"source_file": "guide.md", "chunk_index": 0},
            parent_doc_id="internal-parent",
            chunk_type="text",
        ),
        kb_id="kb-1",
        score_kind="cosine_similarity",
    )

    assert "parent_doc_id" not in chunk
    assert "chunk_type" not in chunk
    KnowledgeBaseSearchResponse.model_validate(
        {
            "documents": [chunk],
            "total_results": 1,
            "search_metadata": {
                "query": "answer",
                "search_type": "semantic",
                "limit": 1,
                "similarity_threshold": 0.1,
                "score_kind": "cosine_similarity",
                "threshold_applied_to": "all_results",
                "explanation": "Cosine similarity.",
            },
        }
    )


def test_document_serialization_maps_adapter_fts_rank_to_public_bm25_score() -> None:
    chunk = document_to_chunk(
        Document(
            id="chunk-1",
            content="keyword hit",
            metadata={"source_file": "guide.md", "fts_rank": 0.61},
        ),
        kb_id="kb-1",
        score_kind="bm25",
    )

    assert chunk["score"] == 0.61
    assert chunk["bm25_score"] == 0.61
    assert chunk["metadata"]["bm25_score"] == 0.61
    assert "fts_rank" not in chunk["metadata"]
    assert "lexical_rank" not in chunk["metadata"]


def test_document_viewer_openapi_exposes_typed_kb_locator() -> None:
    components = app.openapi()["components"]["schemas"]
    locator_schema = components["KnowledgeBaseDocumentViewerLocator"]
    assert locator_schema["properties"]["source"].get("const") == "knowledge_base"
    assert set(locator_schema["required"]) == {"kb_id", "document_id"}
    viewer_schema = components["DocumentViewerResponse"]
    assert "viewer_locator" in viewer_schema["properties"]


def test_knowledge_base_routes_name_the_path_id_and_declare_a_response_schema() -> None:
    paths = {
        path: operations
        for path, operations in app.openapi()["paths"].items()
        if path.startswith("/api/v1/knowledge-bases/")
    }
    templated = [path for path in paths if "{" in path]
    assert templated
    for path in templated:
        if path == "/api/v1/knowledge-bases/deletions/{deletion_id}":
            for operation in paths[path].values():
                parameters = {param["name"]: param for param in operation["parameters"] if param["in"] == "path"}
                assert parameters["deletion_id"]["schema"] == {
                    "type": "string",
                    "format": "uuid",
                    "title": "Deletion Id",
                }
            continue
        assert path.startswith("/api/v1/knowledge-bases/{knowledge_base_id}"), path
        for method, operation in paths[path].items():
            path_params = {param["name"]: param for param in operation["parameters"] if param["in"] == "path"}
            assert path_params["knowledge_base_id"]["schema"] == {
                "type": "string",
                "format": "uuid",
                "description": "The knowledge base id",
                "title": "Knowledge Base Id",
            }, (method, path)
    for path, operations in paths.items():
        for method, operation in operations.items():
            if "204" in operation["responses"]:
                continue
            success = next(code for code in ("200", "201", "202") if code in operation["responses"])
            schema = operation["responses"][success]["content"]["application/json"]["schema"]
            assert schema != {}, (method, path)
            assert schema.get("additionalProperties") is not True, (method, path)
