import io
import json
import os
from pathlib import Path
import sys
import zipfile

from fastapi.testclient import TestClient  # type: ignore
import pytest

from app.middleware.auth0_middleware import get_current_user
from framework.database.connection import set_current_tenant
from main import app
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

# Mark all tests in this module
pytestmark = [pytest.mark.api, pytest.mark.mock_only, pytest.mark.slow]

# Ensure agentflow root is on path
CURRENT_DIR = Path(__file__).parent
AGENTFLOW_ROOT = CURRENT_DIR.parent.parent

if str(AGENTFLOW_ROOT) not in sys.path:
    sys.path.append(str(AGENTFLOW_ROOT))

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


def _kb_name(prefix: str) -> str:
    import uuid

    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def _make_zip_bytes(name_in_zip: str, content: str) -> bytes:
    memfile = io.BytesIO()
    with zipfile.ZipFile(memfile, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name_in_zip, content)
    memfile.seek(0)
    return memfile.read()


def test_create_kb_with_metadata_multi_vector_and_icons():
    kb_name = _kb_name("kb_api_test")

    files = {"files": ("sample.txt", b"This is a test document for KB.", "text/plain")}

    data = {
        "name": kb_name,
        "description": "KB created via API test",
        "tags": "test,api",
        "group": "Knowledge Bases",
        "vector_db_type": "pgvector",
        "chunk_size": "300",
        "chunk_overlap": "25",
        "enable_llm_enrichment": "false",
        # Multi-vector
        "enable_multi_vector": "true",
        "multi_vector_fields": json.dumps(["title", "summary"]),
        "default_title_alpha": "0.1",
        # Appearance
        "icon": "book",
        "icon_color": "red",
        "animation_type": "pulse",
    }

    response = client.post(
        "/api/v1/knowledge-bases",
        files={"files": files["files"]},
        data=data,
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload.get("status") == "completed"
    config = payload.get("configuration") or {}
    assert config.get("vector_db_type") == "pgvector"
    # Appearance persisted
    assert config.get("icon") == "book"
    assert config.get("icon_color") == "red"
    assert config.get("animation_type") == "pulse"
    # Multi-vector exposed
    mv = config.get("multi_vector") or {}
    assert isinstance(mv, dict)
    # Exposed for pgvector KB configs.
    assert mv.get("enabled") in (True, False)
    assert set(mv.get("fields") or []) >= {"title", "summary"}

    # Cleanup KB
    del_resp = client.delete(f"/api/v1/knowledge-bases/{kb_name}")
    assert del_resp.status_code in (200, 404)


def test_create_kb_rejects_unsupported_icon_before_upload_side_effects():
    response = client.post(
        "/api/v1/knowledge-bases",
        files={"files": ("sample.txt", b"This should not be persisted.", "text/plain")},
        data={"name": _kb_name("kb_invalid_icon"), "icon": "book-open"},
    )

    assert response.status_code == 422, response.text
    assert "exact supported SIcon key" in response.text


def test_create_kb_invalid_json_returns_400():
    kb_name = _kb_name("kb_invalid_json")
    files = {"files": ("sample.txt", b"hello", "text/plain")}
    # Invalid JSON for user_metadata
    data = {
        "name": kb_name,
        "description": "desc",
        "vector_db_type": "pgvector",
        "user_metadata": "{invalid-json}",
    }
    response = client.post(
        "/api/v1/knowledge-bases",
        files={"files": files["files"]},
        data=data,
    )
    assert response.status_code == 400


def test_create_kb_with_zip_archive():
    kb_name = _kb_name("kb_zip")
    zip_bytes = _make_zip_bytes("file1.txt", "Zip content for KB test")

    files = {"files": ("archive.zip", zip_bytes, "application/zip")}
    data = {
        "name": kb_name,
        "description": "zip test",
        "vector_db_type": "pgvector",
    }
    response = client.post(
        "/api/v1/knowledge-bases",
        files={"files": files["files"]},
        data=data,
    )
    assert response.status_code == 201, response.text

    # Cleanup
    del_resp = client.delete(f"/api/v1/knowledge-bases/{kb_name}")
    assert del_resp.status_code in (200, 404)


def test_retrieval_rejects_filters_sql_before_kb_lookup():
    # Raw SQL filters are rejected; use metadata_filters instead.
    search_body_sql = {
        "query": "Department",
        "search_type": "semantic",
        "limit": 3,
        "filters_sql": "metadata->>'department'='sales'",
    }
    sr2 = client.post("/api/v1/knowledge-bases/dummy-kb/search", json=search_body_sql)
    assert sr2.status_code == 422, sr2.text
    assert "metadata_filters" in sr2.text


def test_manifest_persistence_after_remove(_monkeypatch):
    kb_name = _kb_name("kb_manifest")
    files = {"files": ("persist.txt", b"Persist test doc", "text/plain")}
    data = {
        "name": kb_name,
        "description": "persist test",
        "vector_db_type": "pgvector",
    }
    create = client.post(
        "/api/v1/knowledge-bases",
        files={"files": files["files"]},
        data=data,
    )
    assert create.status_code == 201, create.text

    # Remove via JSON endpoint and ensure counts go to zero
    rm = client.post(
        f"/api/v1/knowledge-bases/{kb_name}/update-files-json",
        json={
            "action": "remove",
            "remove_filenames": ["persist.txt"],
        },
    )
    assert rm.status_code == 200, rm.text

    after = client.get(f"/api/v1/knowledge-bases/{kb_name}")
    assert after.status_code == 200
    meta = after.json()
    assert meta.get("file_count") == 0
    assert meta.get("chunk_count") == 0

    # Simulate app restart by re-importing main app lifespan
    # Here we call GET /knowledge-bases to force any lazy loading; if the manifest persisted,
    # the KB should still exist with zero files
    lst = client.get("/api/v1/knowledge-bases")
    assert lst.status_code == 200
    kbs = lst.json()
    names = {k.get("name") for k in kbs}
    assert kb_name in names

    # Cleanup
    del_resp = client.delete(f"/api/v1/knowledge-bases/{kb_name}")
    assert del_resp.status_code in (200, 404)


def test_json_append_and_replace_flow(_tmp_path):
    kb_name = _kb_name("kb_json_flow")
    # Seed with one file via create
    files = {"files": ("seed.txt", b"Seed file", "text/plain")}
    data = {
        "name": kb_name,
        "description": "json flow",
        "vector_db_type": "pgvector",
    }
    create = client.post(
        "/api/v1/knowledge-bases",
        files={"files": files["files"]},
        data=data,
    )
    assert create.status_code == 201, create.text

    # Create two files under uploads/knowledge_bases/{kb_name}
    from pathlib import Path

    kb_dir = Path("uploads/knowledge_bases") / kb_name
    kb_dir.mkdir(parents=True, exist_ok=True)
    f1 = kb_dir / "append1.txt"
    f1.write_text("Append one")
    f2 = kb_dir / "append2.txt"
    f2.write_text("Append two")

    # Append using JSON
    app_res = client.post(
        f"/api/v1/knowledge-bases/{kb_name}/update-files-json",
        json={
            "action": "append",
            "file_paths": [str(f1), str(f2)],
        },
    )
    assert app_res.status_code == 200, app_res.text
    meta = client.get(f"/api/v1/knowledge-bases/{kb_name}").json()
    assert meta.get("file_count") >= 3  # seed + 2 appended

    # Create replacement file
    f3 = kb_dir / "replace.txt"
    f3.write_text("Replace content")

    rep_res = client.post(
        f"/api/v1/knowledge-bases/{kb_name}/update-files-json",
        json={
            "action": "replace",
            "file_paths": [str(f3)],
        },
    )
    assert rep_res.status_code == 200, rep_res.text
    meta2 = client.get(f"/api/v1/knowledge-bases/{kb_name}").json()
    assert meta2.get("file_count") == 1

    # Cleanup
    del_resp = client.delete(f"/api/v1/knowledge-bases/{kb_name}")
    assert del_resp.status_code in (200, 404)


@pytest.mark.skipif(
    not os.getenv("DATABASE_URL"),
    reason="DATABASE_URL not configured for pgvector tests",
)
def test_retrieval_filters_on_pgvector_when_available():
    kb_name = _kb_name("kb_pgvector")
    files = {"files": ("pg.txt", b"postgres vector test", "text/plain")}
    data = {
        "name": kb_name,
        "description": "pg test",
        "vector_db_type": "pgvector",
        "user_metadata": json.dumps({"department": "eng"}),
    }
    resp = client.post(
        "/api/v1/knowledge-bases",
        files={"files": files["files"]},
        data=data,
    )
    assert resp.status_code == 201, resp.text

    # metadata_filters pushdown in SQL path
    body = {
        "query": "postgres",
        "search_type": "semantic",
        "top_k": 2,
        "metadata_filters": {"department": "eng"},
    }
    sr = client.post(f"/api/v1/knowledge-bases/{kb_name}/search", json=body)
    assert sr.status_code == 200
    # Cleanup
    del_resp = client.delete(f"/api/v1/knowledge-bases/{kb_name}")
    assert del_resp.status_code in (200, 404)
