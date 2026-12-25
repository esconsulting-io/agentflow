"""Integration contract for ``get_url_context`` executed through ``Tool.run``.

Each case runs against real, freshly provisioned and bootstrapped tenant databases. Pages are replayed by a local
aiohttp server serving HTML recorded on 2026-10-01 (``tests/fixtures/web_pages``). The URL-level SSRF guard runs
unchanged against recorded public DNS answers for the two explicit replay hosts; the test installs the per-loop
pooled session with a resolver that connects those hosts to the owned local server. Private-address and redirect
checks remain real, but this replay does not prove live DNS or public socket behavior. The ``real_api`` case keeps
real DNS and reads a live page.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from io import BytesIO
import logging
import os
from pathlib import Path
import socket
from typing import Any
import uuid

import aiohttp
from aiohttp import web
from aiohttp.abc import AbstractResolver, ResolveResult
from pypdf import PdfWriter
import pytest
import pytest_asyncio

from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.bundled.tools.research import url_context as url_context_module
from agentflow_core.bundled.tools.research.url_context import get_url_context
from agentflow_core.context.tool_context import clear_context
from agentflow_core.database.connection import _tenant_database_registry, get_database, tenant_context
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.extensions import PublicFetchPolicyError, register_public_fetch_policy
from agentflow_core.models.executable import Event, EventType
from agentflow_core.security import public_fetch_policy
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.pdf_documents import Fill, Page, Text, build_pdf
from tests.fixtures.principals import canonical_test_user_id
from tests.fixtures.session_database import clone_migrated_tenant
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
    pytest.mark.usefixtures("short_retry_backoff"),
]

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "web_pages"
_TENANT_PREFIX = "processing-test-url-context-"
_USER_ID = canonical_test_user_id("url-context-integration")
_RECORDED_HOSTS = frozenset({"www.postgresql.org", "example.com"})
_RELEASE_NOTES = "/docs/release/"
_RELEASE_18 = "/docs/release/18.0/"


@dataclass
class Reply:
    status: int
    body: bytes
    content_type: str = "text/html; charset=utf-8"
    headers: dict[str, str] = field(default_factory=dict)


def _page(name: str) -> Reply:
    return Reply(200, (_FIXTURES / name).read_bytes())


class RecordedSite:
    """Serve recorded pages by host and path; queued replies for a path are served before its default."""

    def __init__(self) -> None:
        self.requests: list[str] = []
        self.gate: asyncio.Event | None = None
        self.routes: dict[tuple[str, str], list[Reply]] = {}

    def route(self, host: str, path: str, *replies: Reply) -> None:
        self.routes[(host, path)] = list(replies)

    async def handle(self, request: web.Request) -> web.Response:
        host = request.host.split(":")[0]
        self.requests.append(f"{host}{request.path}")
        if self.gate is not None:
            await self.gate.wait()
        replies = self.routes.get((host, request.path))
        if not replies:
            return web.Response(status=404, text="not recorded")
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        response = web.Response(status=reply.status, body=reply.body, headers=reply.headers)
        response.headers["Content-Type"] = reply.content_type
        return response


class RecordedHostsResolver(AbstractResolver):
    """Connect the recorded public hosts to the local replay server."""

    def __init__(self, port: int) -> None:
        self._port = port

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        if host not in _RECORDED_HOSTS:
            raise AssertionError(f"Unexpected connection to {host}")
        return [
            ResolveResult(hostname=host, host="127.0.0.1", port=self._port, family=socket.AF_INET, proto=0, flags=0)
        ]

    async def close(self) -> None:
        return None


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def url_context_tenants() -> AsyncIterator[tuple[str, str]]:
    """Provision, migrate, and bootstrap two disposable tenant databases."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("get_url_context integration tests require DATABASE_URL for disposable tenant databases")
    clear_context()
    provisioner = TenantProvisioner()
    created: list[str] = []
    try:
        for _ in range(2):
            tenant = f"{_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
            await clone_migrated_tenant(tenant)
            created.append(tenant)
            async with tenant_context(tenant):
                await bootstrap_tenant(await get_database())
        yield created[0], created[1]
    finally:
        for tenant in created:
            entry = _tenant_database_registry.detach_for_testing(tenant)
            if entry is not None:
                await entry.close()
            await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)


@pytest_asyncio.fixture(loop_scope="module")
async def site(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[RecordedSite]:
    original_getaddrinfo = socket.getaddrinfo

    def recorded_addresses(host, port, *args, **kwargs):
        if host in _RECORDED_HOSTS:
            return original_getaddrinfo("93.184.216.34", port, *args, **kwargs)
        if host in {None, "localhost", "127.0.0.1", "::1"}:
            return original_getaddrinfo(host, port, *args, **kwargs)
        raise AssertionError(f"Unexpected DNS lookup for {host}")

    monkeypatch.setattr(socket, "getaddrinfo", recorded_addresses)
    recorded = RecordedSite()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", recorded.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    server = web.TCPSite(runner, "127.0.0.1", 0)
    await server.start()
    port = runner.addresses[0][1]
    loop = asyncio.get_running_loop()
    previous = url_context_module._sessions.clients.get(loop)
    session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=RecordedHostsResolver(port)))
    url_context_module._sessions.clients[loop] = session
    try:
        yield recorded
    finally:
        await session.close()
        if previous is None:
            url_context_module._sessions.clients.pop(loop, None)
        else:
            url_context_module._sessions.clients[loop] = previous
        await runner.cleanup()


def _url(host: str, path: str) -> str:
    """A recorded page's URL with a unique query, so the per-tenant page cache never serves another test's read."""
    return f"http://{host}{path}?case={uuid.uuid4().hex[:10]}"


async def _run(tenant: str, arguments: dict[str, Any]) -> list[Event]:
    async with tenant_context(tenant):
        runtime = build_tool_runtime_context(
            call_id=RealTestDataFactory.create_unique_id("url-context-call"),
            tenant_id=tenant,
            user_id=_USER_ID,
            agent_id="MainAgent",
        )
        return [event async for event in get_url_context.get().run(arguments, runtime=runtime)]


def _final_result(events: list[Event]) -> dict[str, Any]:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert errors == []
    results = [event.content for event in events if event.type == EventType.DELTA and isinstance(event.content, dict)]
    results = [result for result in results if result.get("type") == "url_context_result"]
    assert len(results) == 1
    return results[0]


def _error(events: list[Event]) -> dict[str, Any]:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert len(errors) == 1
    return errors[0]


async def test_get_url_context_returns_a_typed_page_with_collapsed_whitespace(
    url_context_tenants: tuple[str, str],
    site: RecordedSite,
) -> None:
    """Fails when the page contract drifts, the title is lost, or whitespace runs reach the model."""
    site.route("www.postgresql.org", _RELEASE_NOTES, _page("postgresql_release_notes.html"))
    url = _url("www.postgresql.org", _RELEASE_NOTES)

    result = _final_result(await _run(url_context_tenants[0], {"urls": [url]}))

    assert set(result) == {"type", "content_trust", "pages"}
    assert (result["type"], result["content_trust"]) == ("url_context_result", "untrusted_web")
    (page,) = result["pages"]
    text = page.pop("text")
    assert page == {
        "url": url,
        "status": "ok",
        "title": "Release Notes",
        "start_char": 0,
        "truncated": False,
        "total_chars": len(text),
    }
    assert text.startswith("Below is the complete archive of release notes for every version of PostgreSQL.\n")
    assert "PostgreSQL 18\nPostgreSQL 17\n" in text
    assert "  " not in text and "\n\n" not in text and "\t" not in text
    assert len(text) < 700
    assert site.requests == ["www.postgresql.org" + _RELEASE_NOTES]


async def test_get_url_context_pages_a_long_page_from_one_download_and_drops_unfollowable_link_targets(
    url_context_tenants: tuple[str, str],
    site: RecordedSite,
) -> None:
    """Fails when paging loses or repeats page text, a follow-up page downloads again, or fragment and relative link
    targets reach the model."""
    site.route("www.postgresql.org", _RELEASE_18, _page("postgresql_release_18.html"))
    url = _url("www.postgresql.org", _RELEASE_18)

    first = _final_result(await _run(url_context_tenants[0], {"urls": [url], "max_chars": 10_000}))["pages"][0]
    pages = [first]
    while pages[-1]["truncated"]:
        arguments = {"urls": [url], "max_chars": 10_000, "start_char": pages[-1]["next_start_char"]}
        pages.append(_final_result(await _run(url_context_tenants[0], arguments))["pages"][0])

    total_chars = first["total_chars"]
    assert total_chars > 15000
    assert [(page["start_char"], len(page["text"])) for page in pages[:-1]] == [
        (index * 10_000, 10_000) for index in range(len(pages) - 1)
    ]
    assert [page["next_start_char"] for page in pages[:-1]] == [page["start_char"] for page in pages[1:]]
    assert "next_start_char" not in pages[-1]
    assert {page["total_chars"] for page in pages} == {total_chars}
    text = "".join(page["text"] for page in pages)
    assert len(text) == total_chars
    assert "](#" not in text and "](/" not in text and "](</" not in text
    assert site.requests == ["www.postgresql.org" + _RELEASE_18]


_LINKED_ARTICLE = (
    b"<html><head><title>Links</title></head><body><article><h1>Links</h1><p>PostgreSQL is a database system with "
    b'a long history of development and an active community behind it.<sup><a href="#cite-1">[1]</a></sup> It is '
    b'written in <a href="/wiki/C_(language)">C</a> and documented at '
    b'<a href="https://www.postgresql.org/docs/">the docs site</a>, which is maintained by volunteers.</p>'
    b'<p>See also the <a href="/w/index.php?action=edit">edit page</a> for this article and the many related '
    b"pages.</p></article></body></html>"
)


async def test_get_url_context_keeps_followable_links_and_drops_fragment_and_relative_targets(
    url_context_tenants: tuple[str, str],
    site: RecordedSite,
) -> None:
    """Fails when fragment or relative link targets reach the model, or an absolute link target is lost."""
    site.route("example.com", "/article/", Reply(200, _LINKED_ARTICLE))

    page = _final_result(await _run(url_context_tenants[0], {"urls": [_url("example.com", "/article/")]}))["pages"][0]

    assert page["text"] == (
        "Links\nPostgreSQL is a database system with a long history of development and an active community behind "
        "it.\\[1\\] It is written in C and documented at [the docs site](https://www.postgresql.org/docs/), which is "
        "maintained by volunteers.\nSee also the edit page for this article and the many related pages."
    )


@pytest.fixture
def empty_public_fetch_policies() -> Iterator[None]:
    """Run with no registered public fetch policies, then restore the registered ones."""
    registered = public_fetch_policy.snapshot_public_fetch_policies()
    public_fetch_policy.restore_public_fetch_policies({})
    try:
        yield
    finally:
        public_fetch_policy.restore_public_fetch_policies(registered)


async def test_get_url_context_reports_each_failed_page_beside_the_readable_ones(
    url_context_tenants: tuple[str, str],
    site: RecordedSite,
    caplog: pytest.LogCaptureFixture,
    empty_public_fetch_policies: None,
) -> None:
    """Fails when a 404, an SSRF target, or an undecodable page is reported as success, opens a connection to a
    refused target, or fails the whole batch."""

    async def deny_access():
        raise PublicFetchPolicyError("RATE_LIMITED", "Public source access is busy.", retryable=True)

    register_public_fetch_policy("example.com", user_agent="Example contact@example.test", before_request=deny_access)
    site.route("www.postgresql.org", "/", _page("example_com.html"))
    site.route("www.postgresql.org", "/missing/", Reply(404, b"<html>gone</html>"))
    site.route(
        "www.postgresql.org",
        "/latin/",
        Reply(200, b"<html><body><p>caf\xe9</p></body></html>", content_type="text/html; charset=x-unknown-8bit"),
    )
    report = build_pdf(
        [Page([Text((72, 72), "Supplier overview"), Text((72, 92), "Second line")]), Page([Text((72, 72), "Annex")])]
    )
    encrypted = BytesIO()
    writer = PdfWriter(clone_from=BytesIO(report))
    writer.encrypt("reader-password")
    writer.write(encrypted)
    scanned = build_pdf([Page([Fill((72, 72, 300, 300), (0.2, 0.2, 0.2))])])
    for path, body in [("/report.pdf", report), ("/encrypted.pdf", encrypted.getvalue()), ("/scanned.pdf", scanned)]:
        site.route("www.postgresql.org", path, Reply(200, body, content_type="application/pdf"))
    ok_url = _url("www.postgresql.org", "/")
    limited_url = _url("example.com", "/limited/")
    missing_url = _url("www.postgresql.org", "/missing/")
    undecodable_url = _url("www.postgresql.org", "/latin/")
    metadata_url = "http://169.254.169.254/latest/meta-data/"
    localhost_url = "http://localhost:8000/health"
    malformed_url = "http://[broken/"
    pdf_url, encrypted_url, scanned_url = (
        _url("www.postgresql.org", path) for path in ["/report.pdf", "/encrypted.pdf", "/scanned.pdf"]
    )

    with caplog.at_level(logging.WARNING):
        result = _final_result(
            await _run(
                url_context_tenants[0],
                {
                    "urls": [
                        ok_url,
                        missing_url,
                        metadata_url,
                        undecodable_url,
                        localhost_url,
                        malformed_url,
                        limited_url,
                        pdf_url,
                        encrypted_url,
                        scanned_url,
                    ]
                },
            )
        )

    ok, missing, metadata, undecodable, localhost, malformed, limited, pdf, encrypted_pdf, scanned_pdf = result["pages"]
    assert ok == {
        "url": ok_url,
        "status": "ok",
        "title": "Example Domain",
        "text": (
            "This domain is for use in documentation examples without needing permission. This is not a service, "
            "avoid relying on it for testing and monitoring purposes."
        ),
        "start_char": 0,
        "truncated": False,
        "total_chars": 156,
    }
    assert missing == {
        "url": missing_url,
        "status": "error",
        "error_type": "HTTP_ERROR",
        "error_message": "HTTP 404",
        "http_status": 404,
        "is_retryable": False,
    }
    assert metadata == {
        "url": metadata_url,
        "status": "error",
        "error_type": "URL_REFUSED",
        "error_message": "Refused: URL host resolves to a non-public address",
        "is_retryable": False,
    }
    assert (localhost["error_type"], localhost["is_retryable"]) == ("URL_REFUSED", False)
    assert malformed == {
        "url": malformed_url,
        "status": "error",
        "error_type": "URL_REFUSED",
        "error_message": "Refused: URL is malformed",
        "is_retryable": False,
    }
    assert (undecodable["error_type"], undecodable["is_retryable"]) == ("FETCH_FAILED", False)
    assert limited == {
        "url": limited_url,
        "status": "error",
        "error_type": "RATE_LIMITED",
        "error_message": "Public source access is busy.",
        "is_retryable": True,
    }
    assert pdf == {
        "url": pdf_url,
        "status": "ok",
        "text": "Supplier overview\nSecond line\nAnnex",
        "start_char": 0,
        "truncated": False,
        "total_chars": 35,
    }
    assert encrypted_pdf == {
        "url": encrypted_url,
        "status": "error",
        "error_type": "NO_CONTENT",
        "error_message": "PDF is encrypted and cannot be read without a password.",
        "is_retryable": False,
    }
    assert scanned_pdf == {
        "url": scanned_url,
        "status": "error",
        "error_type": "NO_CONTENT",
        "error_message": "No readable text (often a scanned PDF without a text layer).",
        "is_retryable": False,
    }
    assert sorted(site.requests) == sorted(
        [
            "www.postgresql.org/",
            "www.postgresql.org/missing/",
            "www.postgresql.org/latin/",
            "www.postgresql.org/report.pdf",
            "www.postgresql.org/encrypted.pdf",
            "www.postgresql.org/scanned.pdf",
        ]
    )

    refusals = [record for record in caplog.records if getattr(record, "event", None) == "get_url_context.url_refused"]
    assert {record.data["host"] for record in refusals} == {"169.254.169.254", "localhost", None}
    assert all(set(record.data) == {"tool_name", "host", "error_type"} for record in refusals)


async def test_get_url_context_raises_all_urls_failed_when_no_page_is_readable(
    url_context_tenants: tuple[str, str],
    site: RecordedSite,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Preserve HTTP failures and redacted parser diagnostics through the actual all-failed Tool result."""
    site.route("www.postgresql.org", "/forbidden/", Reply(403, b"private provider body"))
    site.route("www.postgresql.org", "/missing/", Reply(404, b"gone"))
    site.route("www.postgresql.org", "/busy/", Reply(503, b"busy"))
    parser_secret = "diagnostic-private-secret"
    site.route(
        "www.postgresql.org",
        "/invalid-header/",
        Reply(200, b"unreadable", headers={"invalid header": f"api_key={parser_secret} " + "x" * 1000}),
    )
    urls = [_url("www.postgresql.org", path) for path in ["/forbidden/", "/missing/", "/busy/"]]
    parser_url = _url("www.postgresql.org", "/invalid-header/")

    with caplog.at_level(logging.WARNING):
        error = _error(await _run(url_context_tenants[0], {"urls": [*urls, parser_url]}))

    assert (error["error_type"], error["retryable"]) == ("ALL_URLS_FAILED", True)
    pages = error["error_info"]["details"]["pages"]
    assert len(pages) == 4
    assert pages[:3] == [
        {
            "url": url,
            "status": "error",
            "error_type": "HTTP_ERROR",
            "error_message": f"HTTP {status}",
            "http_status": status,
            "is_retryable": status == 503,
        }
        for url, status in zip(urls, [403, 404, 503], strict=True)
    ]
    parser = pages[3]
    assert parser == {
        "url": parser_url,
        "status": "error",
        "error_type": "FETCH_FAILED",
        "error_message": parser["error_message"],
        "transport_status": 400,
        "transport_error_type": "ClientResponseError",
        "is_retryable": True,
    }
    assert parser["error_message"].startswith("Fetch failed (ClientResponseError): Invalid header token:")
    assert "api_key=[REDACTED]" in parser["error_message"]
    assert len(parser["error_message"]) <= url_context_module.MAX_PAGE_ERROR_CHARS
    failures = [
        record.data for record in caplog.records if getattr(record, "event", None) == "get_url_context.url_failed"
    ]
    http_failures = [data for data in failures if "http_status" in data]
    assert sorted(data["http_status"] for data in http_failures) == [403, 404, 503]
    assert all(set(data) == {"tool_name", "host", "error_type", "http_status"} for data in http_failures)
    assert [data for data in failures if "transport_status" in data] == [
        {
            "tool_name": "get_url_context",
            "host": "www.postgresql.org",
            "error_type": "FETCH_FAILED",
            "transport_status": 400,
            "transport_error_type": "ClientResponseError",
            "error_message": parser["error_message"],
        }
    ]
    assert parser_secret not in str(error)
    assert parser_secret not in caplog.text
    assert "private provider body" not in caplog.text
    assert site.requests.count("www.postgresql.org/forbidden/") == 1
    assert site.requests.count("www.postgresql.org/missing/") == 1
    assert site.requests.count("www.postgresql.org/busy/") == 2
    assert site.requests.count("www.postgresql.org/invalid-header/") == 1


async def test_get_url_context_follows_a_redirect_and_recovers_from_one_503(
    url_context_tenants: tuple[str, str],
    site: RecordedSite,
) -> None:
    """Fails when final_url is lost after a redirect or a single transient 503 reaches the model."""
    site.route(
        "example.com",
        "/old/",
        Reply(301, b"", headers={"Location": "http://example.com/new/"}),
    )
    site.route("example.com", "/new/", Reply(503, b"busy"), _page("example_com.html"))
    url = _url("example.com", "/old/")

    page = _final_result(await _run(url_context_tenants[0], {"urls": [url]}))["pages"][0]

    assert (page["status"], page["url"], page["final_url"], page["title"]) == (
        "ok",
        url,
        "http://example.com/new/",
        "Example Domain",
    )
    assert site.requests == ["example.com/old/", "example.com/new/", "example.com/old/", "example.com/new/"]


@pytest.mark.parametrize(
    "urls",
    [
        [],
        [f"https://example.com/{index}" for index in range(11)],
        ["file:///etc/passwd"],
        ["https://example.com/a", "https://example.com/a"],
        [" https://example.com/"],
        ["example.com/page"],
    ],
)
async def test_get_url_context_rejects_invalid_urls_before_any_request(
    url_context_tenants: tuple[str, str],
    site: RecordedSite,
    urls: list[str],
) -> None:
    """Fails when an empty, over-limit, non-http(s), duplicate, or padded URL list reaches the network."""
    error = _error(await _run(url_context_tenants[0], {"urls": urls}))

    assert (error["error_type"], error["retryable"]) == ("ToolValidationError", False)
    assert site.requests == []


async def test_get_url_context_shares_one_fetch_per_tenant_and_url(
    url_context_tenants: tuple[str, str],
    site: RecordedSite,
) -> None:
    """Fails when identical concurrent reads fetch twice in one tenant, or a page is reused across tenants."""
    tenant_a, tenant_b = url_context_tenants
    site.route("example.com", "/", _page("example_com.html"))
    url = _url("example.com", "/")
    site.gate = asyncio.Event()

    first_a = asyncio.create_task(_run(tenant_a, {"urls": [url]}))
    second_a = asyncio.create_task(_run(tenant_a, {"urls": [url]}))
    only_b = asyncio.create_task(_run(tenant_b, {"urls": [url]}))
    async with asyncio.timeout(10):
        while len(site.requests) < 2:
            await asyncio.sleep(0.01)
    site.gate.set()
    results = [_final_result(events) for events in await asyncio.gather(first_a, second_a, only_b)]
    repeat_a = _final_result(await _run(tenant_a, {"urls": [url]}))

    assert results[0] == results[1] == results[2] == repeat_a
    assert site.requests == ["example.com/", "example.com/"]


@pytest.mark.real_api
async def test_get_url_context_live_reads_a_public_page(url_context_tenants: tuple[str, str]) -> None:
    """Fails when a live page no longer extracts into an ok page with its title."""
    result = _final_result(await _run(url_context_tenants[0], {"urls": ["https://example.com/"]}))
    await url_context_module.close_url_context_sessions()

    (page,) = result["pages"]
    assert (page["status"], page["title"], page["truncated"]) == ("ok", "Example Domain", False)
    assert "documentation examples" in page["text"]
