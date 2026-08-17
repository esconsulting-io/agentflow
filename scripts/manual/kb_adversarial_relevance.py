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
import re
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
        source = document.get("metadata", {}).get("source_file")
        assert isinstance(source, str) and source, f"Search result has no source_file: {document}"
        sources.append(re.sub(r"^[0-9a-f]{8}_", "", source.rsplit("/", 1)[-1], count=1))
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

            rejected_append = await client.post(
                f"{BASE_URL}/api/v1/knowledge-bases/{kb_id}/update-files",
                data={"action": "append"},
                files=[("files", ("empty.txt", b"", "text/plain"))],
            )
            assert rejected_append.status_code == 422, rejected_append.text
            assert rejected_append.json()["detail"] == "Failed to append 'empty.txt': No chunks extracted from file"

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

            append = await client.post(
                f"{BASE_URL}/api/v1/knowledge-bases/{kb_id}/update-files",
                data={"action": "append"},
                files=[
                    ("files", (filename, content.encode(), "text/plain"))
                    for filename, content in UPDATED_DOCUMENT.items()
                ],
            )
            assert append.status_code == 200, append.text
            remove = await client.post(
                f"{BASE_URL}/api/v1/knowledge-bases/{kb_id}/update-files-json",
                json={"action": "remove", "remove_filenames": ["retention_legacy.txt"]},
            )
            assert remove.status_code == 200, remove.text
            _assert_exact_sources(await _search(client, kb_id, "IRIS-NEW-90"), ["retention_current.txt"])
            _assert_exact_sources(await _search(client, kb_id, "IRIS-OLD-45", search_type="keyword"), [])

            deleted_kb_id = kb_id
            deleted = await client.delete(f"{BASE_URL}/api/v1/knowledge-bases/{deleted_kb_id}")
            assert deleted.status_code == 200, deleted.text
            kb_id = None
            missing = await client.get(f"{BASE_URL}/api/v1/knowledge-bases/{deleted_kb_id}")
            assert missing.status_code == 404, missing.text
            listing = await client.get(f"{BASE_URL}/api/v1/knowledge-bases")
            assert deleted_kb_id not in {item["id"] for item in listing.json()}
            print("PASS adversarial KB lifecycle: precision, recall, update, rejection, and deletion")
        finally:
            if kb_id is not None:
                deleted = await client.delete(f"{BASE_URL}/api/v1/knowledge-bases/{kb_id}")
                assert deleted.status_code in {200, 404}, deleted.text


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--allow-live-mutations", action="store_true")
    arguments = parser.parse_args()
    if not arguments.allow_live_mutations:
        parser.error("--allow-live-mutations is required because this probe creates and deletes a live KB")
    asyncio.run(main())
