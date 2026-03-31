import threading

import pytest
from fastapi.testclient import TestClient  # type: ignore

from main import app

# This test requires full app stack (API + DB + embedding API)
pytestmark = [pytest.mark.integration, pytest.mark.slow]

client = TestClient(app)


def _kb_name(prefix: str = "kb") -> str:
    import uuid

    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def test_zero_downtime_rebuild_under_search_load():
    kb_name = _kb_name("kb_zdt")
    # Create a KB with a moderately sized text
    files = {
        "files": (
            "seed.txt",
            b"This is a seed document for zero downtime test.\n" * 200,
            "text/plain",
        )
    }
    data = {
        "name": kb_name,
        "description": "zdt test",
        "vector_db_type": "pgvector",
        "chunk_size": "300",
        "chunk_overlap": "50",
    }
    resp = client.post(
        "/api/knowledge-bases/create-from-files",
        files={"files": files["files"]},
        data=data,
    )
    assert resp.status_code in (200, 201), resp.text

    # Resolve KB ID from listing to avoid relying on name-based lookup
    lst = client.get("/api/knowledge-bases")
    assert lst.status_code == 200
    kbs = lst.json()
    kb_id = next(k["id"] for k in kbs if k.get("name") == kb_name)

    search_errors: list[str] = []
    stop = threading.Event()

    def search_loop():
        while not stop.is_set():
            s = client.post(
                f"/api/knowledge-bases/{kb_id}/search",
                json={
                    "query": "seed document",
                    "search_type": "hybrid",
                    "top_k": 5,
                },
            )
            if s.status_code != 200:
                search_errors.append(f"HTTP {s.status_code}")

    t = threading.Thread(target=search_loop, daemon=True)
    t.start()

    try:
        # Trigger updates that rebuild index
        append_body = {
            "action": "append",
            "file_paths": [],
        }
        # Create a file under uploads for append
        from pathlib import Path

        kb_dir = Path("uploads/knowledge_bases") / kb_name
        kb_dir.mkdir(parents=True, exist_ok=True)
        f1 = kb_dir / "zdt_append.txt"
        f1.write_text("Zero downtime append file\n" * 50)
        append_body["file_paths"] = [str(f1)]
        a = client.post(f"/api/knowledge-bases/{kb_id}/update-files-json", json=append_body)
        assert a.status_code == 200, a.text

        # Now remove the seed file by basename
        r = client.post(
            f"/api/knowledge-bases/{kb_id}/update-files-json",
            json={
                "action": "remove",
                "remove_filenames": ["seed.txt"],
            },
        )
        assert r.status_code == 200, r.text
    finally:
        stop.set()
        t.join(timeout=2)

    # Ensure no 5xx happened during the rebuilds
    assert not any("HTTP 5" in e for e in search_errors)

    # Cleanup
    del_resp = client.delete(f"/api/knowledge-bases/{kb_id}")
    assert del_resp.status_code in (200, 404)
