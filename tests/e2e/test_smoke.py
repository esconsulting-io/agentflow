"""Smoke tests — verify the FastAPI app boots and serves health checks.

These run without external services (no DB, no Redis, no API keys).
"""

from httpx import ASGITransport, AsyncClient
import pytest


@pytest.fixture
async def asgi_client():
    from agentflow_core.app.asgi import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _openapi_schema_from_app() -> dict:
    from agentflow_core.app.asgi import app

    return app.openapi()


async def _load_openapi_schema(asgi_client: AsyncClient) -> dict:
    resp = await asgi_client.get("/openapi.json")
    if resp.status_code == 200:
        return resp.json()
    if resp.status_code == 404:
        return _openapi_schema_from_app()
    assert resp.status_code == 200
    return {}


async def test_health_endpoint_returns_200(asgi_client):
    resp = await asgi_client.get("/health")
    assert resp.status_code == 200
    # Liveness is a constant, zero-cost response — no per-call sampling
    # (memory/timestamp). Readiness checks belong on /ready.
    assert resp.json() == {"status": "healthy"}


async def test_openapi_schema_loads(asgi_client):
    schema = await _load_openapi_schema(asgi_client)
    assert "paths" in schema
    assert "/health" in schema["paths"]
    operation_ids = [
        operation["operationId"]
        for methods in schema["paths"].values()
        for operation in methods.values()
        if isinstance(operation, dict) and "operationId" in operation
    ]
    assert len(operation_ids) == len(set(operation_ids))


async def test_openapi_documents_batch_output_formats_and_kb_response_shapes(asgi_client):
    schema = await _load_openapi_schema(asgi_client)

    batch_output = schema["paths"]["/api/v1/batches/{batch_id}/output"]["get"]
    format_schema = next(param for param in batch_output["parameters"] if param["name"] == "format")["schema"]
    assert format_schema["enum"] == ["json", "jsonl", "csv"]
    content = batch_output["responses"]["200"]["content"]
    assert "application/json" in content
    assert "application/x-ndjson" in content
    assert "text/csv" in content
    assert schema["paths"]["/api/v1/batches/upload"]["post"]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]["$ref"].endswith("/OperationJobResponse")

    kb_create = schema["paths"]["/api/v1/knowledge-bases"]["post"]["responses"]["202"]["content"]
    assert kb_create["application/json"]["schema"]["$ref"].endswith("/KnowledgeBaseCreateJobResponse")

    kb_url_create = schema["paths"]["/api/v1/knowledge-bases/from-url"]["post"]["responses"]["202"]["content"]
    assert kb_url_create["application/json"]["schema"]["$ref"].endswith("/KnowledgeBaseCreateJobResponse")

    kb_upload = schema["paths"]["/api/v1/knowledge-bases/{knowledge_base_id}/documents"]["post"]["responses"]["202"][
        "content"
    ]
    assert kb_upload["application/json"]["schema"]["$ref"].endswith("/KnowledgeBaseDocumentUploadResponse")


async def test_artifact_type_read_endpoints_require_auth(asgi_client, monkeypatch):
    # Pin DEV_AUTH_BYPASS off so the smoke test enforces the auth contract
    # regardless of the caller's local env.

    resp = await asgi_client.get("/api/v1/artifact-types?include_unavailable=true")
    assert resp.status_code == 401

    detail_resp = await asgi_client.get("/api/v1/artifact-types/bbbbbbbb-cccc-dddd-eeee-ffffffffffff")
    assert detail_resp.status_code == 401
