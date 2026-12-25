"""Static HTML PDF rendering inside the killable native-document worker."""

from __future__ import annotations

import asyncio
from contextlib import closing
from urllib.parse import urlsplit

import aiohttp
from bs4 import BeautifulSoup
from weasyprint import HTML
from weasyprint.urls import FatalURLFetchingError, URLFetcher, URLFetcherResponse

from agentflow_core.document_parsing.native_parser import MAX_HTML_PDF_INPUT_BYTES
from agentflow_core.llm.http_client import create_public_resource_session
from agentflow_core.security.url_safety import fetch_text_with_safe_redirects

MAX_PDF_RESOURCES = 32
MAX_PDF_RESOURCE_BYTES = 4 * 1024 * 1024
MAX_PDF_TOTAL_RESOURCE_BYTES = 16 * 1024 * 1024
MAX_PDF_PAGES = 200
MAX_PDF_OUTPUT_BYTES = 32 * 1024 * 1024


class PdfResourceFetcher(URLFetcher):
    """Cache resources per render and reject every filesystem/private-network route."""

    def __init__(self, *, runner: asyncio.Runner) -> None:
        super().__init__(allowed_protocols=("data",), allow_redirects=False, fail_on_errors=True)
        self.resources: dict[str, tuple[bytes, dict[str, str], str]] = {}
        self.total_bytes = 0
        self.failed = False
        self.runner = runner
        self.session: aiohttp.ClientSession | None = None

    def close(self) -> None:
        if self.session is not None:
            self.runner.run(self.session.close())

    async def _fetch_https(self, url: str) -> tuple[bytes, dict[str, str], str]:
        if self.session is None:
            self.session = await create_public_resource_session()
        response = await fetch_text_with_safe_redirects(
            self.session,
            url,
            timeout=10,
            max_redirects=0,
            max_response_bytes=MAX_PDF_RESOURCE_BYTES,
        )
        if response.status != 200 or urlsplit(response.url).scheme != "https":
            raise ValueError("PDF resource is unavailable or redirected to an insecure URL.")
        return response.body, dict(response.headers), response.url

    def fetch(self, url: str, headers=None) -> URLFetcherResponse:  # noqa: ARG002 - never forward renderer headers
        """Fetch a resource without inheriting credentials, proxies or renderer defaults."""
        if url not in self.resources:
            if len(self.resources) >= MAX_PDF_RESOURCES:
                self.failed = True
                raise FatalURLFetchingError("PDF resource count exceeds the export limit.")
            try:
                scheme = urlsplit(url).scheme
                if scheme == "data":
                    response = super().fetch(url)
                    try:
                        body = response.read(MAX_PDF_RESOURCE_BYTES + 1)
                        resource = body, dict(response.headers), url
                    finally:
                        response.close()
                elif scheme == "https":
                    resource = self.runner.run(self._fetch_https(url))
                else:
                    raise ValueError("PDF resources must use embedded data or public HTTPS URLs.")
                if len(resource[0]) > MAX_PDF_RESOURCE_BYTES:
                    raise ValueError("PDF resource exceeds the byte limit.")
                if self.total_bytes + len(resource[0]) > MAX_PDF_TOTAL_RESOURCE_BYTES:
                    raise ValueError("PDF resources exceed the total byte limit.")
            except Exception as exc:  # noqa: BLE001 - every failed asset must fail the exported document
                self.failed = True
                raise FatalURLFetchingError("PDF resource could not be loaded safely.") from exc
            self.total_bytes += len(resource[0])
            self.resources[url] = resource
        body, resource_headers, final_url = self.resources[url]
        return URLFetcherResponse(final_url, body, resource_headers)


def render_html_pdf(html: str, *, runner: asyncio.Runner) -> bytes:
    """Render authored print CSS, rejecting unbounded output and unexpected embedded files."""
    if not html.strip() or len(html.encode("utf-8")) > MAX_HTML_PDF_INPUT_BYTES:
        raise ValueError("HTML input exceeds the PDF export limit or is empty.")
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(["script", "iframe", "object", "embed", "base"]):
        tag.decompose()
    for tag in soup.find_all(["a", "link"]):
        relations = tag.get("rel")
        if relations is not None and any(relation.lower() == "attachment" for relation in relations):
            tag.decompose()
    with closing(PdfResourceFetcher(runner=runner)) as fetcher:
        document = HTML(string=str(soup), url_fetcher=fetcher).render()
        if not 0 < len(document.pages) <= MAX_PDF_PAGES:
            raise ValueError("PDF exceeds the 200-page export limit.")
        output = document.write_pdf(pdf_forms=False)
        if fetcher.failed:
            raise ValueError("A required PDF resource could not be loaded safely.")
    if not isinstance(output, bytes) or len(output) > MAX_PDF_OUTPUT_BYTES:
        raise ValueError("PDF exceeds the 32 MiB export limit.")
    return output
