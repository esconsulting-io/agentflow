"""Smoke tests — verify the FastAPI app boots and serves health checks.

These run without external services (no DB, no Redis, no API keys).
"""

from httpx import ASGITransport, AsyncClient
import pytest

pytestmark = [pytest.mark.smoke, pytest.mark.critical]


@pytest.fixture
async def client():
    from app.asgi import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _openapi_schema_from_app() -> dict:
    from app.asgi import app

    return app.openapi()


async def _load_openapi_schema(client: AsyncClient) -> dict:
    resp = await client.get("/openapi.json")
    if resp.status_code == 200:
        return resp.json()
    if resp.status_code == 404:
        return _openapi_schema_from_app()
    assert resp.status_code == 200
    return {}


async def test_health_endpoint_returns_200(client):
    resp = await client.get("/health")
    assert resp.status_code == 200
    # Liveness is a constant, zero-cost response — no per-call sampling
    # (memory/timestamp). Readiness checks belong on /ready.
    assert resp.json() == {"status": "healthy"}


async def test_openapi_schema_loads(client):
    schema = await _load_openapi_schema(client)
    assert "paths" in schema
    assert "/health" in schema["paths"]
    operation_ids = [
        operation["operationId"]
        for methods in schema["paths"].values()
        for operation in methods.values()
        if isinstance(operation, dict) and "operationId" in operation
    ]
    assert len(operation_ids) == len(set(operation_ids))


async def test_openapi_documents_batch_output_formats_and_kb_response_shapes(client):
    schema = await _load_openapi_schema(client)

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

    kb_create = schema["paths"]["/api/v1/knowledge-bases"]["post"]["responses"]["201"]["content"]
    assert kb_create["application/json"]["schema"]["$ref"].endswith("/KnowledgeBaseCreateResponse")

    kb_url_create = schema["paths"]["/api/v1/knowledge-bases/create-from-url"]["post"]["responses"]["202"]["content"]
    kb_url_refs = {entry["$ref"] for entry in kb_url_create["application/json"]["schema"]["anyOf"]}
    assert kb_url_refs == {
        "#/components/schemas/KnowledgeBaseUrlCreateResponse",
        "#/components/schemas/KnowledgeBaseCreationOperationResponse",
    }

    kb_upload = schema["paths"]["/api/v1/knowledge-bases/{id}/documents"]["post"]["responses"]["202"]["content"]
    assert kb_upload["application/json"]["schema"]["$ref"].endswith("/KnowledgeBaseDocumentUploadResponse")


async def test_artifact_type_read_endpoints_require_auth(client, monkeypatch):
    # Pin DEV_AUTH_BYPASS off so the smoke test enforces the auth contract
    # regardless of the caller's local env.
    from app.middleware import auth0_middleware

    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", False)
    resp = await client.get("/api/v1/artifacts/types")
    assert resp.status_code == 401

    detail_resp = await client.get("/api/v1/artifact-types/query_result?include_unavailable=true")
    assert detail_resp.status_code == 401


async def test_artifact_type_detail_allows_authenticated_read_of_unavailable_type(client, monkeypatch):
    from app.asgi import app
    from app.endpoints import artifact_types as artifact_types_endpoint
    from app.middleware.auth0_middleware import get_current_user
    from framework.artifacts import Artifact
    from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

    spec = Artifact(
        id="bbbbbbbb-cccc-dddd-eeee-ffffffffffff",
        name="unavailable_detail_fixture",
        description="Unavailable detail fixture",
        label="Unavailable detail fixture",
        icon="sparkles",
        body="Use this artifact to present query results.",
        default_status="Draft",
        in_progress_status="",
        available=False,
    )

    class _FakeDB:
        async def get_agent_names_by_artifact(self, ids: list[str]) -> dict[str, list[str]]:
            return {artifact_id: [] for artifact_id in ids}

    async def _get_database():
        return _FakeDB()

    async def _get_artifact(_db, id_or_name: str, *, include_unavailable: bool = False) -> Artifact:
        assert id_or_name == spec.name
        assert include_unavailable is True
        return spec

    async def _current_user():
        return authenticated_principal_fixture(
            user_id=canonical_test_user_id("artifact-detail-user"),
            tenant_name="test",
        )

    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, _current_user)

    response = await client.get(f"/api/v1/artifact-types/{spec.name}?include_unavailable=true")

    assert response.status_code == 200
    assert response.json()["available"] is False
    assert response.json()["body"] == spec.body
