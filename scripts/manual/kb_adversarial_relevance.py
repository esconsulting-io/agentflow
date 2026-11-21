#!/usr/bin/env python3
"""Run the live adversarial KB lifecycle and relevance acceptance probe.

The target server must be running and configured with a real embedding provider.
Set AGENTFLOW_BASE_URL and optionally EVAL_AUTH_TOKEN or EVAL_M2M_TOKEN. The
required flag acknowledges that the probe creates, updates, and deletes a
uniquely named knowledge base on the target environment.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import os
import uuid

import httpx

BASE_URL = os.getenv("AGENTFLOW_BASE_URL", "http://127.0.0.1:8000").rstrip("/")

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
        filename = document["metadata"]["original_filename"]
        assert isinstance(filename, str) and filename, f"Search result has no original_filename: {document}"
        sources.append(filename)
    return sources


def _assert_exact_sources(payload: dict, expected: list[str]) -> None:
    assert Counter(_source_files(payload)) == Counter(expected)


async def _search(client: httpx.AsyncClient, kb_id: str, query: str, *, search_type: str = "hybrid") -> dict:
    response = await client.post(
        f"{BASE_URL}/api/v1/knowledge-bases/{kb_id}/search",
        json={"query": query, "search_type": search_type, "limit": 100, "enable_mmr": False},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["total_results"] == len(payload["documents"])
    return payload


async def _upload(client: httpx.AsyncClient, kb_id: str, documents: dict[str, bytes]) -> dict:
    """Queue files through the retained-source route and wait for the ingestion job to finish."""
    response = await client.post(
        f"{BASE_URL}/api/v1/knowledge-bases/{kb_id}/documents",
        files=[("files", (filename, content, "text/plain")) for filename, content in documents.items()],
    )
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    for _ in range(180):
        job = await client.get(f"{BASE_URL}/api/v1/batches/{job_id}")
        assert job.status_code == 200, job.text
        payload = job.json()
        if payload["status"] in {"completed", "failed", "cancelled"}:
            return payload
        await asyncio.sleep(1)
    raise AssertionError(f"Ingestion job {job_id} did not finish")


async def _remove(client: httpx.AsyncClient, kb_id: str, filename: str) -> None:
    """Retire the one retained source with this original filename at its current generation."""
    inventory = await client.get(f"{BASE_URL}/api/v1/knowledge-bases/{kb_id}/sources", params={"limit": 1000})
    assert inventory.status_code == 200, inventory.text
    matches = [source for source in inventory.json()["sources"] if source["original_filename"] == filename]
    assert len(matches) == 1, f"Expected one retained source named {filename}: {matches}"
    removed = await client.delete(
        f"{BASE_URL}/api/v1/knowledge-bases/{kb_id}/sources/{matches[0]['document_id']}",
        params={"generation": matches[0]["generation"]},
    )
    assert removed.status_code == 204, removed.text


async def main() -> None:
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
            # Post fail-loudly, a 201 with status "completed" means every file
            # was indexed — extraction failures fail the whole request.
            assert created["status"] == "completed"

            detail = await client.get(f"{BASE_URL}/api/v1/knowledge-bases/{kb_id}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["name"] == kb_name

            empty_upload = await _upload(client, kb_id, {"empty.txt": b""})
            assert empty_upload["status"] == "completed", empty_upload
            assert empty_upload["empty_items"] == 1 and empty_upload["indexed_items"] == 0, empty_upload
            await _remove(client, kb_id, "empty.txt")

            _assert_exact_sources(await _search(client, kb_id, "ORBIT-7319"), ["orbital_maintenance.txt"])
            _assert_exact_sources(
                await _search(
                    client,
                    kb_id,
                    "How quickly must mountain lab workers turn in trip expenses?",
                    search_type="semantic",
                ),
                ["alpine_payroll.txt"],
            )
            _assert_exact_sources(
                await _search(client, kb_id, "Northwind customer escalation owners"),
                ["northwind_east.txt", "northwind_west.txt"],
            )
            _assert_exact_sources(
                await _search(client, kb_id, "How should I prune the roots of a miniature bonsai tree?"),
                [],
            )

            appended = await _upload(
                client, kb_id, {filename: content.encode() for filename, content in UPDATED_DOCUMENT.items()}
            )
            assert appended["status"] == "completed" and appended["indexed_items"] == 1, appended
            await _remove(client, kb_id, "retention_legacy.txt")
            _assert_exact_sources(await _search(client, kb_id, "IRIS-NEW-90"), ["retention_current.txt"])
            _assert_exact_sources(await _search(client, kb_id, "IRIS-OLD-45", search_type="keyword"), [])

            deleted_kb_id = kb_id
            deleted = await client.delete(f"{BASE_URL}/api/v1/knowledge-bases/{deleted_kb_id}")
            assert deleted.status_code == 204, deleted.text
            kb_id = None
            missing = await client.get(f"{BASE_URL}/api/v1/knowledge-bases/{deleted_kb_id}")
            assert missing.status_code == 404, missing.text
            listing = await client.get(f"{BASE_URL}/api/v1/knowledge-bases")
            assert deleted_kb_id not in {item["id"] for item in listing.json()}
            print("PASS adversarial KB lifecycle: precision, recall, upload, empty file, removal, and deletion")
        finally:
            if kb_id is not None:
                deleted = await client.delete(f"{BASE_URL}/api/v1/knowledge-bases/{kb_id}")
                assert deleted.status_code in {204, 404}, deleted.text


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--allow-live-mutations", action="store_true")
    arguments = parser.parse_args()
    if not arguments.allow_live_mutations:
        parser.error("--allow-live-mutations is required because this probe creates and deletes a live KB")
    asyncio.run(main())
