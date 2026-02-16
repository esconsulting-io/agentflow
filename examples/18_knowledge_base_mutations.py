"""
AgentFlow SDK - Knowledge Base Mutations

Demonstrates:
- Read knowledge base metadata/files/documents
- Update knowledge base metadata via PUT /api/knowledge-bases/{id}
- Optional document deletion via DELETE /api/knowledge-bases/{id}/documents/{document_id}
"""

import asyncio
import os
import uuid

import httpx


async def main():
    base_url = os.getenv("AGENTFLOW_ENDPOINT", "http://localhost:8000")
    token = os.getenv("AGENTFLOW_TOKEN")
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    client = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=120.0)

    async def api_get(path: str, *, params: dict | None = None):
        r = await client.get(path, params=params)
        r.raise_for_status()
        return r.json()

    async def api_put(path: str, payload: dict | None = None):
        r = await client.put(path, json=payload)
        r.raise_for_status()
        return r.json()

    async def api_delete(path: str):
        r = await client.delete(path)
        r.raise_for_status()
        return r.json()

    kbs = await api_get("/api/knowledge-bases")
    if not kbs:
        print("No knowledge bases found; skipping mutations example.")
        await client.aclose()
        return

    kb = kbs[0]
    kb_id = kb["id"]
    print(f"Selected KB: {kb.get('name')} ({kb_id})")

    details = await api_get(f"/api/knowledge-bases/{kb_id}")
    print(f"Current description: {details.get('description')}")
    print(f"File count: {details.get('file_count')}, Chunk count: {details.get('chunk_count')}")

    run_id = uuid.uuid4().hex[:8]
    mutation_payload = {
        "description": f"Example 18 metadata update ({run_id})",
        "tags": ["example", "mutation", run_id],
    }

    try:
        updated = await api_put(f"/api/knowledge-bases/{kb_id}", mutation_payload)
        print(f"Updated fields: {updated.get('updated_fields')}")
    except httpx.HTTPStatusError as exc:
        print(f"Metadata update skipped in this environment: {exc.response.text}")

    files = await api_get(f"/api/knowledge-bases/{kb_id}/files")
    print(f"Files listed: {len(files)}")

    docs_payload = await api_get(f"/api/knowledge-bases/{kb_id}/documents")
    docs = docs_payload.get("documents", []) if isinstance(docs_payload, dict) else []
    print(f"Documents listed: {len(docs)}")

    allow_delete = os.getenv("KB_MUTATION_DELETE_DOC", "").lower() == "true"
    if allow_delete and docs:
        document_id = docs[0].get("document_id")
        if document_id:
            deleted = await api_delete(f"/api/knowledge-bases/{kb_id}/documents/{document_id}")
            print(f"Deleted document: {deleted.get('document_id')}")
    else:
        print("Document delete step skipped (set KB_MUTATION_DELETE_DOC=true to enable).")

    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())

