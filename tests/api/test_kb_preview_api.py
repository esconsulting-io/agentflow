import io
import zipfile

from agentflow.main import app  # FastAPI app
from fastapi.testclient import TestClient  # type: ignore

# Mark all tests in this module
pytestmark = [pytest.mark.api, pytest.mark.slow]

client = TestClient(app)


def _zip_bytes(name: str, content: str) -> bytes:
    mem = io.BytesIO()
    with zipfile.ZipFile(mem, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, content)
    mem.seek(0)
    return mem.getvalue()


def _kb_name(prefix: str = "kb") -> str:
    import uuid

    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def test_incremental_remove_via_json_decrements_counts():
    name = _kb_name("kb_remove_json")
    # Use larger content to ensure chunks are created
    content = "This is a test document for knowledge base removal testing.\n" * 20
    files = [
        ("files", ("doc.txt", content.encode(), "text/plain")),
    ]
    data = {
        "name": name,
        "description": "desc",
        "vector_db_type": "faiss",
        "chunk_size": "200",
        "chunk_overlap": "10",
    }
    create = client.post("/knowledge-bases", files=files, data=data)
    assert create.status_code == 201, create.text

    detail = client.get(f"/knowledge-bases/{name}")
    assert detail.status_code == 200
    before = detail.json()
    assert (before.get("file_count") or 0) >= 1
    assert (before.get("chunk_count") or 0) >= 1

    # Get actual filename from files endpoint
    files_resp = client.get(f"/knowledge-bases/{name}/files")
    assert files_resp.status_code == 200
    files_data = files_resp.json()
    assert len(files_data) >= 1
    actual_filename = files_data[0]["filename"]

    rm = client.post(
        f"/knowledge-bases/{name}/update-files-json",
        json={
            "action": "remove",
            "remove_filenames": [actual_filename],
        },
    )
    assert rm.status_code == 200, rm.text
    body = rm.json()
    assert body.get("action") == "remove"
    assert body.get("status") == "completed"

    after = client.get(f"/knowledge-bases/{name}")
    assert after.status_code == 200
    meta = after.json()
    assert meta.get("file_count") == 0
    assert meta.get("chunk_count") == 0

    del_resp = client.delete(f"/knowledge-bases/{name}")
    assert del_resp.status_code in (200, 404)


def test_preview_with_plain_files():
    files = [
        ("files", ("doc1.txt", b"Hello world\nThis is a test document.", "text/plain")),
        ("files", ("doc2.md", b"# Title\n\nSome content here.", "text/markdown")),
    ]
    data = {
        "chunk_size": "500",
        "chunk_overlap": "50",
        "chunking_strategy": "recursive",
    }
    resp = client.post("/knowledge-bases/preview", files=files, data=data)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "preview" in body
    assert "files" in body["preview"]
    assert isinstance(body["preview"]["files"], list)
    assert "suggestions" in body
    # New enriched payload (backward compatible)
    assert "supported_strategies" in body["preview"]
    assert isinstance(body["preview"]["supported_strategies"], list)
    assert "metrics" in body["preview"]
    assert "total_files_sampled" in body["preview"]["metrics"]
    assert "total_sampled_chunks" in body["preview"]["metrics"]
    # Per-file metrics present
    if body["preview"]["files"]:
        f0 = body["preview"]["files"][0]
        assert "metrics" in f0
        assert "sampled_chunks" in f0["metrics"]


def test_preview_with_zip():
    zbytes = _zip_bytes("nested/doc3.txt", "Some text in a nested folder")
    files = [
        ("files", ("archive.zip", zbytes, "application/zip")),
    ]
    resp = client.post("/knowledge-bases/preview", files=files)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "preview" in body
    assert "files" in body["preview"] and isinstance(body["preview"]["files"], list)
    # Supported strategies present
    assert "supported_strategies" in body["preview"]


def test_create_kb_invalid_metadata_json_returns_400():
    files = [
        ("files", ("doc.txt", b"hello world", "text/plain")),
    ]
    data = {
        "name": "kb_invalid_meta",
        "description": "test",
        "user_metadata": '{"a":',  # invalid JSON
    }
    resp = client.post("/knowledge-bases", files=files, data=data)
    assert resp.status_code == 400
    assert "Invalid metadata" in resp.text or "Invalid metadata JSON" in resp.text


def test_create_kb_invalid_user_metadata_type_returns_400():
    files = [
        ("files", ("doc.txt", b"hello world", "text/plain")),
    ]
    data = {
        "name": "kb_invalid_user_meta_type",
        "description": "test",
        "user_metadata": "[]",  # wrong type
    }
    resp = client.post("/knowledge-bases", files=files, data=data)
    assert resp.status_code == 400
    assert "user_metadata must be a JSON object" in resp.text


def test_create_kb_invalid_per_file_metadata_type_returns_400():
    files = [
        ("files", ("doc.txt", b"hello world", "text/plain")),
    ]
    data = {
        "name": "kb_invalid_per_file_meta_type",
        "description": "test",
        "per_file_metadata": "[]",  # wrong type
    }
    resp = client.post("/knowledge-bases", files=files, data=data)
    assert resp.status_code == 400
    assert "per_file_metadata must be a JSON object" in resp.text


def test_create_kb_invalid_multi_vector_fields_type_returns_400():
    files = [
        ("files", ("doc.txt", b"hello world", "text/plain")),
    ]
    data = {
        "name": "kb_invalid_mv_fields",
        "description": "test",
        "enable_multi_vector": "true",
        "multi_vector_fields": '{"title":1}',  # wrong type
    }
    resp = client.post("/knowledge-bases", files=files, data=data)
    assert resp.status_code == 400
    assert "multi_vector_fields must be a JSON array of strings" in resp.text
