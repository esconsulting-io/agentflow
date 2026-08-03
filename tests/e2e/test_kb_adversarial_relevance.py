"""Live adversarial acceptance test for the complete knowledge-base lifecycle.

This test intentionally uses the public HTTP surface and the configured real
embedding provider. It creates and deletes a uniquely named KB, so it must be
explicitly enabled against an endpoint where the caller may manage test data.
"""

from __future__ import annotations

from collections import Counter
import os
import re
import uuid

import httpx
import pytest

pytestmark = [pytest.mark.e2e, pytest.mark.live]

BASE_URL = os.getenv("AGENTFLOW_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
RUN_LIVE = os.getenv("RUN_LIVE_KB_ADVERSARIAL") == "1"

INITIAL_DOCUMENTS = {
    "orbital_maintenance.txt": (
        "Project Lantern maintains the Asteria orbital weather satellite. "
        "Its emergency coolant override identifier is ORBIT-7319. Technicians "
        "must inspect the xenon loop before enabling that override."
    ),
    "alpine_payroll.txt": (
        "Project Juniper governs employee reimbursement at the alpine research "
        "station. Staff submit travel receipts within seventeen calendar days, "
        "and finance pays approved claims in the next payroll cycle."
    ),
    "northwind_east.txt": (
        "Northwind customer escalations in the eastern region are owned by Mira "
        "Chen. Page code EAST-482 is the authoritative escalation reference."
    ),
    "northwind_west.txt": (
        "Northwind customer escalations in the western region are owned by Tomas "
        "Ibarra. Page code WEST-614 is the authoritative escalation reference."
    ),
    "retention_legacy.txt": (
        "Project Iris legacy audit exports are retained for forty-five days. "
        "The historical policy identifier is IRIS-OLD-45."
    ),
}

UPDATED_DOCUMENT = {
    "retention_current.txt": (
        "Project Iris current audit exports are retained for ninety days. "
        "The replacement policy identifier is IRIS-NEW-90."
    )
}


def _auth_headers() -> dict[str, str]:
    token = os.getenv("EVAL_AUTH_TOKEN") or os.getenv("EVAL_M2M_TOKEN")
    return {"Authorization": f"Bearer {token}"} if token else {}


def _source_files(payload: dict) -> list[str]:
    sources: list[str] = []
    for document in payload["documents"]:
        source = document.get("metadata", {}).get("source_file")
        assert isinstance(source, str) and source, f"Search result has no source_file: {document}"
        filename = source.rsplit("/", 1)[-1]
        sources.append(re.sub(r"^[0-9a-f]{8}_", "", filename, count=1))
    return sources


def _assert_exact_sources(payload: dict, expected: list[str]) -> None:
    assert Counter(_source_files(payload)) == Counter(expected)


async def _search(
    client: httpx.AsyncClient,
    kb_id: str,
    query: str,
    *,
    search_type: str = "hybrid",
) -> dict:
    response = await client.post(
        f"{BASE_URL}/api/v1/knowledge-bases/{kb_id}/search",
        json={
            "query": query,
            "search_type": search_type,
            "limit": 100,
            "enable_mmr": False,
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["total_results"] == len(payload["documents"])
    return payload


@pytest.mark.skipif(not RUN_LIVE, reason="Set RUN_LIVE_KB_ADVERSARIAL=1 to create live test data")
@pytest.mark.asyncio
async def test_live_kb_lifecycle_has_exact_precision_and_recall() -> None:
    """Five live examples must return the complete and only relevant source set."""
    kb_name = f"codex_kb_adversarial_{uuid.uuid4().hex[:10]}"
    kb_id: str | None = None

    async with httpx.AsyncClient(headers=_auth_headers(), timeout=180.0) as client:
        try:
            create = await client.post(
                f"{BASE_URL}/api/v1/knowledge-bases",
                files=[
                    ("files", (filename, content.encode(), "text/plain"))
                    for filename, content in INITIAL_DOCUMENTS.items()
                ],
                data={
                    "name": kb_name,
                    "description": "Disposable adversarial KB retrieval fixture",
                    "chunk_size": "512",
                    "overlap_percentage": "0",
                    "enable_llm_enrichment": "false",
                },
            )
            assert create.status_code == 201, create.text
            created = create.json()
            kb_id = created["id"]
            uuid.UUID(kb_id)
            assert created["files_uploaded"] == len(INITIAL_DOCUMENTS)
            assert created["status"] == "completed"

            detail = await client.get(f"{BASE_URL}/api/v1/knowledge-bases/{kb_id}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["name"] == kb_name

            rejected_append = await client.post(
                f"{BASE_URL}/api/v1/knowledge-bases/{kb_id}/update-files",
                data={"action": "append"},
                files=[("files", ("empty.txt", b"", "text/plain"))],
            )
            assert rejected_append.status_code == 422, rejected_append.text
            assert rejected_append.json()["detail"] == ("Failed to append 'empty.txt': No chunks extracted from file")

            # Example 1: an exact opaque identifier has one and only one owner.
            exact = await _search(client, kb_id, "ORBIT-7319", search_type="hybrid")
            _assert_exact_sources(exact, ["orbital_maintenance.txt"])

            # Example 2: a paraphrase must find the semantically matching policy only.
            semantic = await _search(
                client,
                kb_id,
                "How quickly must mountain lab workers turn in trip expenses?",
                search_type="semantic",
            )
            _assert_exact_sources(semantic, ["alpine_payroll.txt"])

            # Example 3: broad relevant intent must recall both matching regional records.
            complete = await _search(client, kb_id, "Northwind customer escalation owners")
            _assert_exact_sources(complete, ["northwind_east.txt", "northwind_west.txt"])

            # Example 4: unrelated intent must not leak a merely-nearest document.
            irrelevant = await _search(
                client,
                kb_id,
                "How should I prune the roots of a miniature bonsai tree?",
            )
            _assert_exact_sources(irrelevant, [])

            # Example 5: append and remove must immediately change the searchable index.
            append = await client.post(
                f"{BASE_URL}/api/v1/knowledge-bases/{kb_id}/update-files",
                data={"action": "append"},
                files=[
                    ("files", (filename, content.encode(), "text/plain"))
                    for filename, content in UPDATED_DOCUMENT.items()
                ],
            )
            assert append.status_code == 200, append.text
            assert append.json()["chunks"] == len(INITIAL_DOCUMENTS) + len(UPDATED_DOCUMENT), append.text
            remove = await client.post(
                f"{BASE_URL}/api/v1/knowledge-bases/{kb_id}/update-files-json",
                json={"action": "remove", "remove_filenames": ["retention_legacy.txt"]},
            )
            assert remove.status_code == 200, remove.text
            assert remove.json()["files"] == len(INITIAL_DOCUMENTS)
            assert remove.json()["chunks"] == len(INITIAL_DOCUMENTS)

            current = await _search(client, kb_id, "IRIS-NEW-90")
            _assert_exact_sources(current, ["retention_current.txt"])
            # Use the lexical branch to verify that the removed identifier is
            # no longer indexed. The replacement policy is still semantically
            # related to a query for the superseded policy.
            stale = await _search(client, kb_id, "IRIS-OLD-45", search_type="keyword")
            _assert_exact_sources(stale, [])

            deleted_kb_id = kb_id
            deleted = await client.delete(f"{BASE_URL}/api/v1/knowledge-bases/{deleted_kb_id}")
            assert deleted.status_code == 200, deleted.text
            kb_id = None

            missing = await client.get(f"{BASE_URL}/api/v1/knowledge-bases/{deleted_kb_id}")
            assert missing.status_code == 404, missing.text
            listing = await client.get(f"{BASE_URL}/api/v1/knowledge-bases")
            assert listing.status_code == 200, listing.text
            assert deleted_kb_id not in {item["id"] for item in listing.json()}
        finally:
            if kb_id is not None:
                deleted = await client.delete(f"{BASE_URL}/api/v1/knowledge-bases/{kb_id}")
                assert deleted.status_code in {200, 404}, deleted.text
