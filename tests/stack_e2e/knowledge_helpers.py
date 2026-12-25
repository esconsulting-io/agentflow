"""Knowledge-base helpers for the stack E2E suite (tests/stack_e2e/test_knowledge.py).

Everything goes over HTTP to the stack from ``scripts/stack_e2e.sh``; ingestion
runs in the real worker against the tenant's LocalStack bucket, and embeddings
come from the scripted provider's ``/v1/embeddings`` (hashed bag of words), so
a query ranks the document it shares the most words with first.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import threading
import time
from typing import Any, TypeVar
import uuid
import zipfile

import httpx

from tests.stack_e2e.platform_helpers import signed_user

T = TypeVar("T")
POLL_SECONDS = 0.5
OPERATION_TIMEOUT = 120.0


# The code-defined eval actor (agentflow_core/evals/actor.py): sending the fixture header remaps the dev-bypass
# principal to it, and unlike the bypass user it is not a tenant admin. Only honoured on get_current_user routes.
def regular_user() -> dict[str, str]:
    """A non-admin user of the stack tenant (dev-bypass callers are all tenant admins)."""
    return signed_user("stack-e2e-regular-user")


def wait_for(description: str, probe: Callable[[], T | None], *, timeout: float = OPERATION_TIMEOUT) -> T:
    """Poll ``probe`` until it returns a value; fail with the description at the deadline."""
    deadline = time.monotonic() + timeout
    while True:
        value = probe()
        if value is not None:
            return value
        assert time.monotonic() < deadline, f"timed out after {timeout:.0f}s waiting for {description}"
        time.sleep(POLL_SECONDS)


def unique(label: str) -> str:
    return f"{label} {uuid.uuid4().hex[:8]}"


def wait_for_batch(api: httpx.Client, job_id: str) -> dict[str, Any]:
    """Terminal state of a worker batch job (KB creation, ingestion, reindex, retries)."""

    def probe() -> dict[str, Any] | None:
        response = api.get(f"/batches/{job_id}")
        assert response.status_code == 200, response.text
        job = response.json()
        return job if job["status"] in {"completed", "failed", "cancelled"} else None

    return wait_for(f"batch job {job_id}", probe)


def create_kb_from_files(
    api: httpx.Client,
    name: str,
    files: list[tuple[str, bytes, str]],
    **form: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """POST /knowledge-bases, wait for its creation job; returns (202 body, terminal batch job).

    The KB is saved inactive with one ``kb_reindex`` job; it becomes listed and searchable when the job completes.
    """
    response = api.post(
        "/knowledge-bases",
        data={"name": name, "enable_llm_enrichment": "false", **form},
        files=[("files", file) for file in files],
    )
    assert response.status_code == 202, response.text
    accepted = response.json()
    return accepted, wait_for_batch(api, accepted["job_id"])


def ready_kb(api: httpx.Client, name: str, files: list[tuple[str, bytes, str]], **form: str) -> str:
    accepted, job = create_kb_from_files(api, name, files, **form)
    assert job["status"] == "completed", job
    return accepted["knowledge_base_id"]


def sources(api: httpx.Client, kb_id: str, **headers: str) -> dict[str, Any]:
    response = api.get(f"/knowledge-bases/{kb_id}/sources", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def search(api: httpx.Client, kb_id: str, query: str, **body: Any) -> list[dict[str, Any]]:
    response = api.post(f"/knowledge-bases/{kb_id}/search", json={"query": query, "limit": 10, **body})
    assert response.status_code == 200, response.text
    return response.json()["documents"]


def upload_documents(
    api: httpx.Client, kb_id: str, files: list[tuple[str, bytes, str]], *, replacing: dict[str, Any] | None = None
) -> dict[str, Any]:
    """POST /knowledge-bases/{id}/documents (optionally replacing one retained source); returns the finished job."""
    data = {}
    if replacing is not None:
        data["replacement"] = json.dumps(
            {"document_id": replacing["document_id"], "generation": replacing["generation"]}
        )
    response = api.post(f"/knowledge-bases/{kb_id}/documents", data=data, files=[("files", file) for file in files])
    assert response.status_code == 202, response.text
    return wait_for_batch(api, response.json()["job_id"])


def scripted_chat(
    api: httpx.Client, provider: httpx.Client, agent_id: str, message: str, steps: list[dict[str, Any]], **body: Any
) -> tuple[str, list[dict[str, Any]]]:
    """Stream one turn answered by a registered fake-LLM script (fake_llm_scripts.py) with the agent's own tools."""
    token = uuid.uuid4().hex[:16]
    provider.post("/__e2e/scripts", json={"token": token, "steps": steps}).raise_for_status()
    response = api.post(
        f"/agents/{agent_id}/chat",
        json={
            "message": f"STACK_E2E_SCRIPT {token} {message}",
            "message_id": f"up_{uuid.uuid4().hex}",
            "stream": True,
            **body,
        },
    )
    assert response.status_code == 200, response.text
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    accepted = [event for event in events if event["type"] == "stream_accepted"]
    assert accepted, events[:5]
    assert not [event for event in events if event["type"] == "error"], events
    return accepted[0]["content"]["conversation_id"], events


def zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def kb_ids(api: httpx.Client) -> set[str]:
    response = api.get("/knowledge-bases")
    assert response.status_code == 200, response.text
    return {kb["id"] for kb in response.json()}


def creation_job_ids(api: httpx.Client) -> set[str]:
    """The caller's KB build jobs (creation from files queues one ``kb_reindex`` job per KB)."""
    response = api.get("/batches", params={"operation": "kb_reindex", "limit": 1000})
    assert response.status_code == 200, response.text
    return {job["id"] for job in response.json()["jobs"]}


# --------------------------------------------------------------------------- local website
class StaticSite:
    """A threaded HTTP server serving fixed pages; unknown paths 404, ``status`` overrides per path."""

    def __init__(self, host: str, pages: dict[str, str], status: dict[str, int]) -> None:
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API
                site.hits.append(self.path)
                code = status.get(self.path, 200 if self.path in pages else 404)
                body = pages.get(self.path, "<html><body>error</body></html>").encode()
                self.send_response(code)
                content_type = "text/plain" if self.path == "/robots.txt" else "text/html; charset=utf-8"
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: Any) -> None:
                return

        self.hits: list[str] = []
        self.server = ThreadingHTTPServer((host, 0), Handler)
        self.url = f"http://{host}:{self.server.server_address[1]}"

    @contextlib.contextmanager
    def serving(self) -> Iterator[StaticSite]:
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        try:
            yield self
        finally:
            self.server.shutdown()
            self.server.server_close()
