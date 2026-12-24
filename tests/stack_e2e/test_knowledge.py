"""Knowledge-base workflows (Bugspray area ``knowledge``) against the disposable stack.

Each test drives the real HTTP API and the real worker: uploads land in the
tenant's LocalStack bucket, ingestion and embedding run in the worker, and the
scripted provider answers embeddings and model turns. See ``conftest.py`` for
how to run and ``knowledge_helpers.py`` for the shared plumbing.
"""

from __future__ import annotations

from collections.abc import Iterator
import os
import uuid

import httpx
import pytest

from tests.stack_e2e.knowledge_helpers import (
    StaticSite,
    create_kb_from_files,
    creation_job_ids,
    kb_ids,
    ready_kb,
    regular_user,
    scripted_chat,
    search,
    sources,
    unique,
    upload_documents,
    wait_for_batch,
    zip_bytes,
)
from tests.stack_e2e.stack_client import MAIN_AGENT_ID, root_text

pytestmark = [pytest.mark.stack, pytest.mark.live]

ROBOTICS = (
    b"Field robotics handbook\n\nThe quadruped robot calibrates its gyroscope before every patrol. "
    b"Gyroscope drift beyond two degrees grounds the quadruped until a technician recalibrates it.\n"
)
BAKERY = (
    b"Sourdough bakery notes\n\nThe sourdough starter is fed rye flour every morning. "
    b"A starter that smells of acetone needs two feedings of rye flour before baking.\n"
)


@pytest.fixture
def knowledge_bases(api: httpx.Client) -> Iterator[list[str]]:
    """KB ids a test created; deleted afterwards."""
    created: list[str] = []
    yield created
    for kb_id in created:
        api.delete(f"/knowledge-bases/{kb_id}")


@pytest.fixture
def two_doc_kb(api: httpx.Client, knowledge_bases: list[str]) -> str:
    kb_id = ready_kb(
        api,
        unique("Robots and bread"),
        [("robotics.txt", ROBOTICS, "text/plain"), ("bakery.md", BAKERY, "text/markdown")],
    )
    knowledge_bases.append(kb_id)
    return kb_id


# --------------------------------------------------------------------------- WF:knowledge/create-from-files
def test_preview_then_create_reports_each_file_and_keeps_originals(
    api: httpx.Client, knowledge_bases: list[str]
) -> None:
    """Fails if preview has side effects, creation drops a file's outcome, or an original isn't retained."""
    files = [("robotics.txt", ROBOTICS, "text/plain"), ("bakery.md", BAKERY, "text/markdown")]
    kbs_before, jobs_before = kb_ids(api), creation_job_ids(api)

    preview = api.post("/knowledge-bases/preview", files=[("files", file) for file in files])
    assert preview.status_code == 200, preview.text
    previewed = {item["original_name"]: item for item in preview.json()["preview"]["files"]}
    assert set(previewed) == {"robotics.txt", "bakery.md"}
    assert all(item["error"] is None and item["chunks"] for item in previewed.values()), previewed
    assert "gyroscope" in previewed["robotics.txt"]["chunks"][0]["content_preview"]
    assert kb_ids(api) == kbs_before and creation_job_ids(api) == jobs_before, "preview created state"

    # Creation is accepted (202) with an inactive KB and one build job; the worker publishes it.
    accepted, job = create_kb_from_files(api, unique("Create from files"), files)
    kb_id = accepted["knowledge_base_id"]
    knowledge_bases.append(kb_id)
    assert job["status"] == "completed" and job["indexed_items"] == 2, job
    assert kb_id in kb_ids(api)

    inventory = sources(api, kb_id)
    by_name = {source["original_filename"]: source for source in inventory["sources"]}
    assert set(by_name) == {"robotics.txt", "bakery.md"}, inventory
    assert inventory["total_count"] == 2 and inventory["processing_count"] == 0
    for source in by_name.values():
        assert source["state"] == "indexed" and source["chunk_count"] >= 1, source
        assert source["published_generation"] == source["generation"], source

    for name, content in ((name, content) for name, content, _ in files):
        original = api.get(
            "/documents/download",
            params={"source": "knowledge_base", "kb_id": kb_id, "document_id": by_name[name]["document_id"]},
        )
        assert original.status_code == 200, original.text
        assert original.content == content, f"{name} original bytes changed"


@pytest.mark.parametrize(
    ("label", "archive"),
    [
        ("path traversal", zip_bytes({"ok.txt": ROBOTICS, "../evil.txt": b"escaped the upload directory"})),
        ("empty archive", zip_bytes({})),
    ],
)
def test_unsafe_or_empty_zip_is_rejected_without_a_partial_kb(api: httpx.Client, label: str, archive: bytes) -> None:
    """Fails if an unsafe or empty zip is accepted or leaves a KB or build job behind."""
    kbs_before, jobs_before = kb_ids(api), creation_job_ids(api)
    response = api.post(
        "/knowledge-bases",
        data={"name": unique(f"Bad zip {label}"), "enable_llm_enrichment": "false"},
        files=[("files", ("bundle.zip", archive, "application/zip"))],
    )
    assert 400 <= response.status_code < 500, (label, response.status_code, response.text)
    assert kb_ids(api) == kbs_before, f"{label}: a KB was created"
    assert creation_job_ids(api) == jobs_before, f"{label}: a build job was queued"


# --------------------------------------------------------------------------- WF:knowledge/create-from-website
def _site_host() -> str:
    host = os.environ.get("E2E_PUBLIC_SITE_HOST")
    assert host, (
        "E2E_PUBLIC_SITE_HOST must name a globally routable address bound on this host (scripts/stack_e2e.sh "
        "aliases one onto loopback on Linux with passwordless sudo): the crawler's SSRF guard refuses loopback and "
        "private addresses"
    )
    return host


def test_website_crawl_publishes_good_pages_and_lists_failed_ones(
    api: httpx.Client, knowledge_bases: list[str]
) -> None:
    """Fails if a crawled page isn't searchable or a failed page is dropped silently."""
    marker = f"heliotrope{uuid.uuid4().hex[:6]}"
    pages = {
        "/robots.txt": "User-agent: *\nAllow: /\n",
        "/": (
            "<html><head><title>Lighthouse keeping</title></head><body><main><h1>Lighthouse keeping</h1>"
            f"<p>The keeper trims the {marker} lamp wick at dusk and logs the lens rotation.</p>"
            '<a href="/fog">Fog signals</a> <a href="/missing">Missing page</a> <a href="/broken">Broken</a>'
            "</main></body></html>"
        ),
        "/fog": (
            "<html><head><title>Fog signals</title></head><body><main><h1>Fog signals</h1>"
            "<p>The diaphone fog horn sounds two blasts every minute in dense fog.</p></main></body></html>"
        ),
    }
    site = StaticSite(_site_host(), pages, status={"/broken": 500})
    with site.serving():
        preview = api.post("/knowledge-bases/website-preview", data={"website_url": f"{site.url}/"})
        assert preview.status_code == 200, preview.text
        assert marker in preview.text, preview.text[:2000]

        response = api.post(
            "/knowledge-bases/from-url",
            data={
                "name": unique("Lighthouse site"),
                "website_url": f"{site.url}/",
                "max_crawl_depth": "1",
                "max_crawl_pages": "10",
                "crawl_delay": "0",
                "enable_llm_enrichment": "false",
            },
        )
        assert response.status_code == 202, response.text
        kb_id = response.json()["knowledge_base_id"]
        knowledge_bases.append(kb_id)
        job = wait_for_batch(api, response.json()["job_id"])
    assert job["status"] == "completed", job

    hits = search(api, kb_id, f"{marker} lamp wick")
    assert hits and marker in hits[0]["content"], hits
    assert any("diaphone" in hit["content"] for hit in search(api, kb_id, "diaphone fog horn blasts"))

    assert {"/", "/fog", "/missing", "/broken"} <= set(site.hits), site.hits
    # Crawled KBs keep no retained-original inventory, so /sources refuses them; failed pages live on the KB.
    untracked = api.get(f"/knowledge-bases/{kb_id}/sources")
    assert untracked.status_code == 409 and untracked.json()["code"] == "source_inventory_untracked", untracked.text

    # Failed pages are kept as crawl warnings on the KB rather than dropped.
    kb = api.get(f"/knowledge-bases/{kb_id}")
    assert kb.status_code == 200, kb.text
    warnings = {
        (warning["url"].removeprefix(site.url), warning["status_code"])
        for warning in kb.json()["source_config"]["website_crawl"]["warnings"]
    }
    assert warnings == {("/missing", 404), ("/broken", 500)}, kb.json()["source_config"]


# --------------------------------------------------------------------------- WF:knowledge/search-kb
def test_search_ranks_filters_and_rejects_malformed_filters(api: httpx.Client, two_doc_kb: str) -> None:
    """Fails if ranking ignores the query, a metadata filter doesn't narrow, or a bad filter isn't a 422."""
    top = search(api, two_doc_kb, "gyroscope drift quadruped")[0]
    assert "gyroscope" in top["content"], top
    top = search(api, two_doc_kb, "sourdough starter rye flour")[0]
    assert "sourdough" in top["content"], top

    unfiltered = search(api, two_doc_kb, "the before every")
    assert {hit["metadata"]["file_extension"] for hit in unfiltered} == {".txt", ".md"}, unfiltered
    narrowed = search(api, two_doc_kb, "the before every", metadata_filters={"file_extension": ".md"})
    assert narrowed and {hit["metadata"]["file_extension"] for hit in narrowed} == {".md"}, narrowed

    for path, body in (
        (f"/knowledge-bases/{two_doc_kb}/search", {"query": "x", "metadata_filters": {"value": {"$in": "nope"}}}),
        ("/knowledge-bases/search", {"query": "x", "kb_ids": [two_doc_kb], "metadata_filters": {"$bogus": []}}),
    ):
        response = api.post(path, json=body)
        assert response.status_code == 422, (path, response.text)

    multi = api.post("/knowledge-bases/search", json={"query": "acetone starter feedings", "kb_ids": [two_doc_kb]})
    assert multi.status_code == 200, multi.text
    assert "acetone" in multi.json()["documents"][0]["content"], multi.json()


def test_chat_is_refused_an_unassigned_kb_and_cites_an_assigned_one(
    api: httpx.Client, provider: httpx.Client, two_doc_kb: str, conversations: list[str]
) -> None:
    """Fails if chat may search a KB the agent lacks, or an assigned KB's content doesn't reach the answer."""
    detached = api.delete(f"/agents/{MAIN_AGENT_ID}/knowledge-bases/{two_doc_kb}")
    assert detached.status_code == 204, detached.text
    refused = api.post(
        f"/agents/{MAIN_AGENT_ID}/chat",
        json={
            "message": "What grounds the quadruped?",
            "message_id": f"up_{uuid.uuid4().hex}",
            "stream": False,
            "knowledge_bases": [two_doc_kb],
        },
    )
    assert refused.status_code == 403, refused.text

    attached = api.put(f"/agents/{MAIN_AGENT_ID}/knowledge-bases/{two_doc_kb}")
    assert attached.status_code == 200, attached.text
    conversation_id, events = scripted_chat(
        api,
        provider,
        MAIN_AGENT_ID,
        "what grounds the quadruped?",
        [
            {"tool": "retrieval", "arguments": {"query": "gyroscope drift grounds quadruped"}},
            {"text": "STACK_E2E_CITED {tool_output}"},
        ],
        knowledge_bases=[two_doc_kb],
    )
    conversations.append(conversation_id)
    _, result = root_text(events)
    assert "STACK_E2E_CITED" in result and "Gyroscope drift beyond two degrees" in result, result
    assert two_doc_kb in result, "the retrieval result the answer quotes doesn't name the assigned KB"


# --------------------------------------------------------------------------- WF:knowledge/browse-kb-content
def test_browse_content_sources_and_exact_originals(api: httpx.Client, two_doc_kb: str) -> None:
    """Fails if browsing loses chunks or frontend fields, the inventory drops a file, or the viewer alters bytes."""
    page = api.get(f"/knowledge-bases/{two_doc_kb}/content", params={"page": 1})
    assert page.status_code == 200, page.text
    body = page.json()
    chunks = body["chunks"]
    assert chunks and all(chunk["id"] and chunk["content"] for chunk in chunks), body
    joined = " ".join(chunk["content"] for chunk in chunks)
    assert "gyroscope" in joined and "sourdough" in joined
    assert (body["page"], body["total_pages"], body["total_chunks"]) == (1, 1, len(chunks)), body
    for chunk in chunks:
        assert chunk["kb_id"] == two_doc_kb and chunk["citation_id"] and chunk["viewer_locator"], chunk

    inventory = sources(api, two_doc_kb)
    by_name = {source["original_filename"]: source for source in inventory["sources"]}
    assert set(by_name) == {"robotics.txt", "bakery.md"} and inventory["total_count"] == 2

    for name, content in (("robotics.txt", ROBOTICS), ("bakery.md", BAKERY)):
        params = {"source": "knowledge_base", "kb_id": two_doc_kb, "document_id": by_name[name]["document_id"]}
        viewer = api.get("/documents/viewer", params=params)
        assert viewer.status_code == 200, viewer.text
        download = api.get("/documents/download", params=params)
        assert download.status_code == 200 and download.content == content, name


# --------------------------------------------------------------------------- WF:knowledge/update-and-reindex
def test_replacing_a_file_publishes_new_content_and_reindex_keeps_search(api: httpx.Client, two_doc_kb: str) -> None:
    """Fails if a replacement doesn't publish atomically or reindex breaks search."""
    revised = ROBOTICS + b"\nRevision two: the quadruped now carries a lidar periscope for tunnel inspections.\n"
    before = {source["original_filename"]: source for source in sources(api, two_doc_kb)["sources"]}
    assert not any("periscope" in hit["content"] for hit in search(api, two_doc_kb, "lidar periscope tunnel"))

    job = upload_documents(api, two_doc_kb, [("robotics.txt", revised, "text/plain")], replacing=before["robotics.txt"])
    assert job["status"] == "completed" and job["indexed_items"] == 1, job
    inventory = sources(api, two_doc_kb)
    after = {source["original_filename"]: source for source in inventory["sources"]}
    assert inventory["total_count"] == 2, inventory
    assert after["robotics.txt"]["document_id"] != before["robotics.txt"]["document_id"], "replacement kept old id"
    assert after["robotics.txt"]["state"] == "indexed", after
    assert after["bakery.md"]["published_generation"] == before["bakery.md"]["published_generation"]
    hits = search(api, two_doc_kb, "lidar periscope tunnel")
    assert "periscope" in hits[0]["content"], hits
    assert sum("Gyroscope drift" in hit["content"] for hit in search(api, two_doc_kb, "gyroscope drift")) == 1, (
        "the replaced generation is still searchable next to the new one"
    )

    reindex = api.post(f"/knowledge-bases/{two_doc_kb}/reindex")
    assert reindex.status_code == 202, reindex.text
    during = search(api, two_doc_kb, "sourdough starter rye flour")
    assert during and "sourdough" in during[0]["content"], "search broke while reindexing"
    finished = wait_for_batch(api, str(reindex.json()["job_id"]))
    assert finished["status"] == "completed", finished
    assert "periscope" in search(api, two_doc_kb, "lidar periscope tunnel")[0]["content"]
    assert "sourdough" in search(api, two_doc_kb, "sourdough starter rye flour")[0]["content"]


def test_failed_source_keeps_published_content_and_retries_from_the_retained_original(
    api: httpx.Client, knowledge_bases: list[str]
) -> None:
    """Fails if a broken file deletes published content, isn't reported, or a retry can't reuse the original."""
    kb_id = ready_kb(api, unique("Retry source"), [("robotics.txt", ROBOTICS, "text/plain")])
    knowledge_bases.append(kb_id)
    job = upload_documents(api, kb_id, [("manual.pdf", b"%PDF-1.7 this is not really a pdf", "application/pdf")])
    assert job["failed_items"] == 1, job

    inventory = sources(api, kb_id)
    failed = next(source for source in inventory["sources"] if source["original_filename"] == "manual.pdf")
    assert failed["state"] == "failed" and failed["published_generation"] is None, inventory
    assert "gyroscope" in search(api, kb_id, "gyroscope drift quadruped")[0]["content"]

    retry = api.post(
        f"/knowledge-bases/{kb_id}/sources/retry",
        json={"sources": [{"document_id": failed["document_id"], "generation": failed["generation"]}]},
    )
    assert retry.status_code == 202, retry.text
    assert retry.json()["files_queued"] == 1
    retried = wait_for_batch(api, retry.json()["job_id"])
    assert retried["failed_items"] == 1, "a corrupt retained original can't index on retry"
    after = {source["document_id"]: source for source in sources(api, kb_id)["sources"]}
    assert after[failed["document_id"]]["state"] == "failed", after
    assert "gyroscope" in search(api, kb_id, "gyroscope drift quadruped")[0]["content"]


# --------------------------------------------------------------------------- WF:knowledge/kb-catalog-visibility
def test_catalog_availability_needs_admin_and_agent_counts_match(
    api: httpx.Client, two_doc_kb: str, knowledge_bases: list[str]
) -> None:
    """A peer can read only the explicitly public KB and cannot change its availability."""
    shared = ready_kb(api, unique("Shared bakery"), [("bakery.md", BAKERY, "text/markdown")], visibility="public")
    knowledge_bases.append(shared)
    peer = regular_user()
    regular = api.get("/knowledge-bases", headers=peer)
    assert regular.status_code == 200, regular.text
    visible = {kb["id"] for kb in regular.json()}
    assert shared in visible
    assert two_doc_kb not in visible
    for kb_id, expected in ((shared, 200), (two_doc_kb, 404)):
        result = api.post(f"/knowledge-bases/{kb_id}/search", json={"query": "rye flour"}, headers=peer)
        assert result.status_code == expected, result.text
        if expected == 200:
            assert "rye flour" in result.json()["documents"][0]["content"]

    denied = api.patch(f"/knowledge-bases/{shared}", json={"available": False}, headers=peer)
    assert denied.status_code == 403, denied.text
    disabled = api.patch(f"/knowledge-bases/{shared}", json={"available": False})
    assert disabled.status_code == 200, disabled.text
    try:
        regular = api.get("/knowledge-bases", headers=peer)
        assert regular.status_code == 200, regular.text
        assert shared not in {kb["id"] for kb in regular.json()}, "regular user sees a disabled KB"
    finally:
        enabled = api.patch(f"/knowledge-bases/{shared}", json={"available": True})
        assert enabled.status_code == 200, enabled.text

    api.delete(f"/agents/{MAIN_AGENT_ID}/knowledge-bases/{two_doc_kb}")
    attached = api.put(f"/agents/{MAIN_AGENT_ID}/knowledge-bases/{two_doc_kb}")
    assert attached.status_code == 200, attached.text
    agent_kbs = api.get(f"/agents/{MAIN_AGENT_ID}/knowledge-bases")
    assert agent_kbs.status_code == 200, agent_kbs.text
    card = next(kb for kb in agent_kbs.json() if kb["id"] == two_doc_kb)
    inventory = sources(api, two_doc_kb)
    assert card["file_count"] == inventory["total_count"] == 2, card
    assert card["chunk_count"] == sum(source["chunk_count"] for source in inventory["sources"]), card
