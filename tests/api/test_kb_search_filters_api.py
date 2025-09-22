import uuid

from agentflow.main import app
from fastapi.testclient import TestClient  # type: ignore

client = TestClient(app)


def _kb_name(prefix: str = "kb") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def _create_simple_kb(name: str):
    files = [
        (
            "files",
            ("doc_sales.txt", b"department:sales\nhello from sales", "text/plain"),
        ),
        ("files", ("doc_hr.txt", b"department:hr\nhello from hr", "text/plain")),
    ]
    data = {
        "name": name,
        "description": "desc",
        "user_metadata": '{"department":"general"}',
        "vector_db_type": "faiss",
    }
    resp = client.post("/knowledge-bases", files=files, data=data)
    assert resp.status_code == 201, resp.text
    return name


def test_search_with_metadata_filters():
    name = _kb_name("test_search")
    _create_simple_kb(name)
    # Post search with metadata_filters selecting department general (from user_metadata)
    body = {
        "query": "hello",
        "metadata_filters": {"department": "general"},
        "top_k": 5,
    }
    resp = client.post(f"/knowledge-bases/{name}/search", json=body)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "results" in data


def test_search_with_filters_sql():
    name = _kb_name("test_sql")
    _create_simple_kb(name)
    # Basic SQL predicate; backend may downgrade for FAISS
    body = {
        "query": "hello",
        "filters_sql": "metadata->>'department'='general'",
        "top_k": 5,
    }
    resp = client.post(f"/knowledge-bases/{name}/search", json=body)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "results" in data
