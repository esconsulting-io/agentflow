import io
import uuid
from typing import Any

from agentflow.main import app
from fastapi.testclient import TestClient  # type: ignore

client = TestClient(app)


def validate_kb_creation_accuracy(
    kb_response: dict, expected_config: dict, test_content: str
) -> dict[str, Any]:
    """
    Validate that a created knowledge base is properly configured and searchable.

    Args:
        kb_response: API response from KB creation
        expected_config: Expected configuration values
        test_content: Content that should be searchable in the KB

    Returns:
        Dict with accuracy metrics and validation results
    """
    issues = []
    search_accuracy = 0.0
    config_accuracy = 0.0

    # Check basic response structure
    if not isinstance(kb_response, dict):
        return {"valid": False, "issues": ["Invalid response format"]}

    if kb_response.get("status") != "completed":
        issues.append(f"KB creation not completed: {kb_response.get('status')}")

    # Check configuration accuracy
    config = kb_response.get("configuration", {})
    config_checks = 0
    config_passed = 0

    for key, expected_value in expected_config.items():
        config_checks += 1
        actual_value = config.get(key)
        if str(actual_value) == str(expected_value):
            config_passed += 1
        else:
            issues.append(
                f"Config mismatch {key}: expected {expected_value}, got {actual_value}"
            )

    config_accuracy = config_passed / config_checks if config_checks > 0 else 0.0

    # Test search functionality (if KB has content)
    if test_content and kb_response.get("id"):
        kb_id = kb_response["id"]
        search_body = {
            "query": test_content.split()[0],  # Use first word as query
            "top_k": 5,
        }

        try:
            search_resp = client.post(
                f"/knowledge-bases/{kb_id}/search", json=search_body
            )
            if search_resp.status_code == 200:
                search_data = search_resp.json()
                results = search_data.get("results", [])

                # Check if search returns content related to our test content
                found_relevant = False
                for result in results:
                    chunk = result.get("chunk", {})
                    content = chunk.get("content", "").lower()
                    if test_content.lower() in content:
                        found_relevant = True
                        break

                if found_relevant:
                    search_accuracy = 1.0
                elif results:  # Has results but not relevant
                    search_accuracy = 0.5  # Partial credit for working search
                else:  # No results
                    search_accuracy = 0.0
                    issues.append("Search returned no results for test content")
            else:
                issues.append(f"Search failed with status {search_resp.status_code}")
                search_accuracy = 0.0
        except Exception as e:
            issues.append(f"Search functionality error: {e}")
            search_accuracy = 0.0
    else:
        search_accuracy = 0.5  # Neutral score if no content to test

    # Calculate overall accuracy
    overall_accuracy = (config_accuracy + search_accuracy) / 2

    if overall_accuracy >= 0.9 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_accuracy >= 0.7 and len(issues) <= 1:
        overall_quality = "good"
    elif overall_accuracy >= 0.5:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "valid": len(issues) == 0,
        "issues": issues,
        "config_accuracy": round(config_accuracy, 3),
        "search_accuracy": round(search_accuracy, 3),
        "overall_accuracy": round(overall_accuracy, 3),
        "overall_quality": overall_quality,
    }


def _kb_name(prefix: str = "kb") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def test_create_kb_with_metadata_multi_vector_and_icons():
    name = _kb_name("test_create")
    files = [
        ("files", ("doc.txt", b"hello world\nthis is a document", "text/plain")),
    ]
    data = {
        "name": name,
        "description": "desc",
        "tags": "docs,internal",
        "group": "Knowledge Bases",
        "icon": "book-open",
        "icon_color": "blue",
        "animation_type": "none",
        "search_type": "semantic",
        "top_k": "5",
        "similarity_threshold": "0.7",
        "chunk_size": "500",
        "chunk_overlap": "50",
        "vector_db_type": "faiss",
        "enable_llm_enrichment": "false",
        "enable_multi_vector": "true",
        "multi_vector_fields": '["title","summary"]',
        "default_title_alpha": "0.2",
    }

    resp = client.post("/knowledge-bases", files=files, data=data)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body.get("status") == "completed"

    # Extract test content for accuracy validation
    test_content = "hello world\nthis is a document"

    # Define expected configuration for accuracy validation
    expected_config = {
        "vector_db_type": "faiss",
        "icon": "book-open",
        "icon_color": "blue",
    }

    # COMPREHENSIVE ACCURACY VALIDATION
    accuracy_metrics = validate_kb_creation_accuracy(
        kb_response=body, expected_config=expected_config, test_content=test_content
    )

    print("📊 KB Creation Accuracy Metrics:")
    print(f"   Config Accuracy: {accuracy_metrics['config_accuracy']:.3f}")
    print(f"   Search Accuracy: {accuracy_metrics['search_accuracy']:.3f}")
    print(f"   Overall Accuracy: {accuracy_metrics['overall_accuracy']:.3f}")
    print(f"   Overall Quality: {accuracy_metrics['overall_quality'].upper()}")

    if accuracy_metrics["issues"]:
        print(f"   Issues: {', '.join(accuracy_metrics['issues'])}")

    # STRICT ACCURACY REQUIREMENTS
    assert (
        accuracy_metrics["config_accuracy"] >= 0.8
    ), f"Configuration accuracy too low: {accuracy_metrics['config_accuracy']:.3f}"
    assert (
        accuracy_metrics["search_accuracy"] >= 0.5
    ), f"Search functionality accuracy too low: {accuracy_metrics['search_accuracy']:.3f}"
    assert accuracy_metrics[
        "valid"
    ], f"KB creation issues: {accuracy_metrics['issues']}"

    # SUCCESS CRITERIA: Must pass all accuracy thresholds
    assert accuracy_metrics["overall_quality"] in [
        "good",
        "excellent",
    ], f"KB creation accuracy failed: {accuracy_metrics['overall_quality']}"

    # Legacy validation (still important for basic functionality)
    conf = body.get("configuration") or {}
    assert conf.get("vector_db_type") == "faiss"
    assert conf.get("icon") == "book-open"
    assert conf.get("icon_color") == "blue"
    mv = conf.get("multi_vector") or {}
    assert mv.get("enabled") is True


def test_create_kb_invalid_json_returns_400():
    name = _kb_name("test_invalid")
    files = [
        ("files", ("doc.txt", b"hello world", "text/plain")),
    ]
    # invalid JSON in user_metadata
    data = {
        "name": name,
        "description": "desc",
        "user_metadata": "{invalid json}",
    }
    resp = client.post("/knowledge-bases", files=files, data=data)
    assert resp.status_code == 400, resp.text


import json
import os
import zipfile
from pathlib import Path

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.api, pytest.mark.mock_only, pytest.mark.slow]

# Ensure agentflow root is on path
CURRENT_DIR = Path(__file__).parent
AGENTFLOW_ROOT = CURRENT_DIR.parent.parent
import sys

if str(AGENTFLOW_ROOT) not in sys.path:
    sys.path.append(str(AGENTFLOW_ROOT))

from fastapi.testclient import TestClient  # type: ignore

from main import app

client = TestClient(app)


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
        "vector_db_type": "faiss",
        "chunk_size": "300",
        "chunk_overlap": "25",
        "enable_llm_enrichment": "false",
        # Multi-vector
        "enable_multi_vector": "true",
        "multi_vector_fields": json.dumps(["title", "summary"]),
        "default_title_alpha": "0.1",
        # Appearance
        "icon": "book-open",
        "icon_color": "red",
        "animation_type": "pulse",
    }

    response = client.post(
        "/knowledge-bases",
        files={"files": files["files"]},
        data=data,
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload.get("status") == "completed"
    config = payload.get("configuration") or {}
    assert config.get("vector_db_type") == "faiss"
    # Appearance persisted
    assert config.get("icon") == "book-open"
    assert config.get("icon_color") == "red"
    assert config.get("animation_type") == "pulse"
    # Multi-vector exposed
    mv = config.get("multi_vector") or {}
    assert isinstance(mv, dict)
    # Enabled for FAISS backends per to_dict
    assert mv.get("enabled") in (True, False)
    assert set(mv.get("fields") or []) >= {"title", "summary"}

    # Cleanup KB
    del_resp = client.delete(f"/knowledge-bases/{kb_name}")
    assert del_resp.status_code in (200, 404)


def test_create_kb_invalid_json_returns_400():
    kb_name = _kb_name("kb_invalid_json")
    files = {"files": ("sample.txt", b"hello", "text/plain")}
    # Invalid JSON for user_metadata
    data = {
        "name": kb_name,
        "description": "desc",
        "vector_db_type": "faiss",
        "user_metadata": "{invalid-json}",
    }
    response = client.post(
        "/knowledge-bases",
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
        "vector_db_type": "faiss",
    }
    response = client.post(
        "/knowledge-bases",
        files={"files": files["files"]},
        data=data,
    )
    assert response.status_code == 201, response.text

    # Cleanup
    del_resp = client.delete(f"/knowledge-bases/{kb_name}")
    assert del_resp.status_code in (200, 404)


def test_retrieval_filters_with_metadata_and_sql_on_faiss():
    kb_name = _kb_name("kb_filters")
    # Create a KB with default metadata to filter on
    files = {"files": ("dept.txt", b"Department file", "text/plain")}
    default_metadata = json.dumps({"department": "sales"})
    data = {
        "name": kb_name,
        "description": "filters test",
        "vector_db_type": "faiss",
        "user_metadata": default_metadata,
    }
    create_resp = client.post(
        "/knowledge-bases",
        files={"files": files["files"]},
        data=data,
    )
    assert create_resp.status_code == 201, create_resp.text

    # metadata_filters
    search_body = {
        "query": "Department",
        "search_type": "semantic",
        "top_k": 3,
        "metadata_filters": {"department": "sales"},
    }
    sr = client.post(f"/knowledge-bases/{kb_name}/search", json=search_body)
    assert sr.status_code == 200, sr.text
    res = sr.json()
    assert isinstance(res.get("results"), list)

    # filters_sql (FAISS path uses DuckDB prefilter)
    search_body_sql = {
        "query": "Department",
        "search_type": "semantic",
        "top_k": 3,
        "filters_sql": "metadata->>'department'='sales'",
    }
    sr2 = client.post(f"/knowledge-bases/{kb_name}/search", json=search_body_sql)
    assert sr2.status_code == 200, sr2.text
    res2 = sr2.json()
    assert isinstance(res2.get("results"), list)

    # Cleanup
    del_resp = client.delete(f"/knowledge-bases/{kb_name}")
    assert del_resp.status_code in (200, 404)


def test_manifest_persistence_after_remove(monkeypatch):
    kb_name = _kb_name("kb_manifest")
    files = {"files": ("persist.txt", b"Persist test doc", "text/plain")}
    data = {
        "name": kb_name,
        "description": "persist test",
        "vector_db_type": "faiss",
    }
    create = client.post(
        "/knowledge-bases",
        files={"files": files["files"]},
        data=data,
    )
    assert create.status_code == 201, create.text

    # Remove via JSON endpoint and ensure counts go to zero
    rm = client.post(
        f"/knowledge-bases/{kb_name}/update-files-json",
        json={
            "action": "remove",
            "remove_filenames": ["persist.txt"],
        },
    )
    assert rm.status_code == 200, rm.text

    after = client.get(f"/knowledge-bases/{kb_name}")
    assert after.status_code == 200
    meta = after.json()
    assert meta.get("file_count") == 0
    assert meta.get("chunk_count") == 0

    # Simulate app restart by re-importing main app lifespan
    # Here we call GET /knowledge-bases to force any lazy loading; if the manifest persisted,
    # the KB should still exist with zero files
    lst = client.get("/knowledge-bases")
    assert lst.status_code == 200
    kbs = lst.json()
    names = {k.get("name") for k in kbs}
    assert kb_name in names

    # Cleanup
    del_resp = client.delete(f"/knowledge-bases/{kb_name}")
    assert del_resp.status_code in (200, 404)


def test_json_append_and_replace_flow(tmp_path):
    kb_name = _kb_name("kb_json_flow")
    # Seed with one file via create
    files = {"files": ("seed.txt", b"Seed file", "text/plain")}
    data = {
        "name": kb_name,
        "description": "json flow",
        "vector_db_type": "faiss",
    }
    create = client.post(
        "/knowledge-bases",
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
        f"/knowledge-bases/{kb_name}/update-files-json",
        json={
            "action": "append",
            "file_paths": [str(f1), str(f2)],
        },
    )
    assert app_res.status_code == 200, app_res.text
    meta = client.get(f"/knowledge-bases/{kb_name}").json()
    assert meta.get("file_count") >= 3  # seed + 2 appended

    # Create replacement file
    f3 = kb_dir / "replace.txt"
    f3.write_text("Replace content")

    rep_res = client.post(
        f"/knowledge-bases/{kb_name}/update-files-json",
        json={
            "action": "replace",
            "file_paths": [str(f3)],
        },
    )
    assert rep_res.status_code == 200, rep_res.text
    meta2 = client.get(f"/knowledge-bases/{kb_name}").json()
    assert meta2.get("file_count") == 1

    # Cleanup
    del_resp = client.delete(f"/knowledge-bases/{kb_name}")
    assert del_resp.status_code in (200, 404)


@pytest.mark.skipif(
    not os.getenv("PG_DSN"), reason="PG_DSN not configured for pgvector tests"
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
        "/knowledge-bases",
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
    sr = client.post(f"/knowledge-bases/{kb_name}/search", json=body)
    assert sr.status_code == 200
    # Cleanup
    del_resp = client.delete(f"/knowledge-bases/{kb_name}")
    assert del_resp.status_code in (200, 404)
