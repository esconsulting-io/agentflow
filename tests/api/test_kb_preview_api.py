import io
from types import SimpleNamespace
from unittest.mock import AsyncMock
import zipfile

from fastapi.testclient import TestClient  # type: ignore
import pytest

from app.asgi import app
from app.middleware.auth0_middleware import get_current_user
from framework.database.connection import set_current_tenant
from framework.services import ServiceRegistry
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

# Mark all tests in this module
pytestmark = pytest.mark.api

client = TestClient(app)


@pytest.fixture(autouse=True)
def _auth_user_override():
    async def _current_user():
        set_current_tenant("test")
        return authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|test"),
            email="test@example.com",
            tenant_name="test",
            token_scopes=("agentflow:admin",),
        )

    previous = app.dependency_overrides.get(get_current_user)
    app.dependency_overrides[get_current_user] = _current_user
    try:
        yield
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = previous
        set_current_tenant(None)


def _zip_bytes(name: str, content: str) -> bytes:
    mem = io.BytesIO()
    with zipfile.ZipFile(mem, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, content)
    mem.seek(0)
    return mem.getvalue()


def test_preview_with_plain_files_does_not_dispatch_automatic_model_suggestions(monkeypatch: pytest.MonkeyPatch):
    model_call = AsyncMock(return_value=SimpleNamespace(choices=[]))
    original_get = ServiceRegistry.get

    def get_service(name, service_type=None):
        if name == "llm_service":
            return SimpleNamespace(create_chat_completion=model_call)
        return original_get(name, service_type)

    monkeypatch.setattr(ServiceRegistry, "get", get_service)
    files = [
        ("files", ("doc1.txt", b"Hello world\nThis is a test document.", "text/plain")),
        ("files", ("doc2.md", b"# Title\n\nSome content here.", "text/markdown")),
    ]
    data = {
        "chunk_size": "500",
        "overlap_percentage": "0.10",
        "chunking_strategy": "recursive",
        "enable_llm_enrichment": "false",
    }
    resp = client.post("/api/v1/knowledge-bases/preview", files=files, data=data)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    model_call.assert_not_awaited()
    assert body["suggestions"]["kb_description"] is None
    assert body["suggestions"]["metadata_suggestions"] == []
    assert "supported_strategies" in body["preview"]
    assert isinstance(body["preview"]["supported_strategies"], list)
    assert body["preview"]["metrics"] == {
        "total_files_sampled": 2,
        "total_sampled_chunks": 2,
    }

    preview_files = {file_result["original_name"]: file_result for file_result in body["preview"]["files"]}
    assert set(preview_files) == {"doc1.txt", "doc2.md"}
    assert preview_files["doc1.txt"]["error"] is None
    assert preview_files["doc1.txt"]["metrics"] == {
        "sampled_chunks": 1,
        "approx_word_count": 0,
        "approx_token_count": 9,
        "approx_character_count": 36,
        "estimated_total_chunks": 1,
    }
    assert preview_files["doc2.md"]["error"] is None
    assert preview_files["doc2.md"]["metrics"] == {
        "sampled_chunks": 1,
        "approx_word_count": 0,
        "approx_token_count": 7,
        "approx_character_count": 27,
        "estimated_total_chunks": 1,
    }


def test_preview_with_zip():
    zbytes = _zip_bytes("nested/doc3.txt", "Some text in a nested folder")
    files = [
        ("files", ("archive.zip", zbytes, "application/zip")),
    ]
    resp = client.post("/api/v1/knowledge-bases/preview", files=files)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "preview" in body
    assert "files" in body["preview"] and isinstance(body["preview"]["files"], list)
    # Supported strategies present
    assert "supported_strategies" in body["preview"]


def test_preview_rejects_unsafe_zip_member():
    zbytes = _zip_bytes("../evil.txt", "nope")
    files = [
        ("files", ("archive.zip", zbytes, "application/zip")),
    ]

    resp = client.post("/api/v1/knowledge-bases/preview", files=files)

    assert resp.status_code == 400
    assert "Unsafe zip entry path" in resp.text


def test_create_kb_invalid_multi_vector_fields_type_returns_400():
    files = [("files", ("doc.txt", b"hello world", "text/plain"))]
    data = {
        "name": "kb-invalid-multi-vector-fields",
        "description": "test",
        "enable_multi_vector": "true",
        "multi_vector_fields": '{"title":1}',  # wrong type — dict, not array
    }
    resp = client.post("/api/v1/knowledge-bases", files=files, data=data)
    assert resp.status_code == 400
    assert "multi_vector_fields must be a JSON array" in resp.text
