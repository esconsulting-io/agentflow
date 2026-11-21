import asyncio
from collections.abc import AsyncGenerator
from dataclasses import dataclass
import ipaddress
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import aiohttp
from aiohttp import TCPConnector
from bs4 import BeautifulSoup

from framework.knowledge.base import BaseKnowledgeSource, Document, EnrichmentFailedError
from framework.knowledge.chunking import ChunkingConfig
from framework.knowledge.sources.html_text import extract_html_text
from framework.knowledge.sources.url_safety import (
    PublicNetworkResolver,
    UnsafeUrlError,
    UrlHostResolutionError,
    assert_url_fetch_allowed,
    fetch_text_with_safe_redirects,
    parse_http_url,
)
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text

# The bare stdlib module logger never reaches output under the app's logging
# config (only uvicorn.* loggers get handlers; everything else inherits the
# root logger's WARNING level and lastResort handler), which made robots.txt
# compliance unobservable in production. The framework logger owns its own
# INFO-level structured handler.
logger = get_logger()

# Hard cap for request pacing. robots.txt Crawl-delay clamps to this, and the
# KB endpoints validate user-configured crawl delays against the same value.
MAX_CRAWL_DELAY_SECONDS = 10.0

CRAWLER_USER_AGENT = "Mozilla/5.0 (compatible; AgentFlowBot/1.0)"
# RobotFileParser matches only the lowercased token before "/", so the full UA above
# would match a robots group named "Mozilla" and never one named "AgentFlowBot".
ROBOTS_USER_AGENT = "AgentFlowBot"


class WebsiteIngestionError(RuntimeError):
    """Website crawling yielded no usable HTML documents or was refused by robots.txt."""


@dataclass(frozen=True)
class _RobotsUnreachable:
    """robots.txt answered 5xx or the host was unreachable: RFC 9309 §2.3.1.4 complete disallow."""

    robots_url: str
    reason: str


class WebsiteKnowledgeSource(BaseKnowledgeSource):
    """
    A knowledge source that intelligently crawls and scrapes websites
    """

    def __init__(
        self,
        url: str,
        chunking_config: ChunkingConfig,
        max_depth: int = 3,
        max_pages: int = 20,
        # Rate limiting
        delay_between_requests: float = 1.0,
        # Content filtering
        exclude_patterns: list[str] | None = None,
        include_patterns: list[str] | None = None,
        enrichment_schema=None,
        kb_metadata: dict | None = None,
        timeout: int = 30,
        # Cap on the robots.txt Crawl-delay contribution to request pacing. Preview
        # crawls pass their own (tighter) interactive cap; real crawls keep the max.
        max_robots_crawl_delay: float = MAX_CRAWL_DELAY_SECONDS,
    ):
        parsed_start_url = parse_http_url(url)
        self.start_url = parsed_start_url.geturl()
        self.max_depth = max_depth
        self.max_pages = max_pages
        self.delay_between_requests = max(0.0, float(delay_between_requests))
        self.exclude_patterns = exclude_patterns or []
        self.include_patterns = include_patterns or []
        self.timeout = timeout
        self.max_robots_crawl_delay = max_robots_crawl_delay
        self._initialize_source(chunking_config, enrichment_schema, kb_metadata)

        # Crawling state
        self.visited_urls: set[str] = set()
        self.urls_to_visit: list[tuple[str, int]] = []  # (url, depth)
        self.crawl_errors: list[dict[str, str | int]] = []
        # host -> parsed rules, None (robots.txt unavailable: allow all) or unreachable (disallow all)
        self._robots_parsers: dict[str, RobotFileParser | _RobotsUnreachable | None] = {}

        # Extract netlocs for same-origin crawl restriction. Keep this
        # port-sensitive so a crawl from example.com:8080 cannot discover
        # example.com:9000 just because the hostname matches, while still
        # allowing common bare-domain <-> www canonical redirects.
        self.primary_domain = parsed_start_url.netloc.lower()
        self.primary_hostname = (parsed_start_url.hostname or "").rstrip(".").lower()
        self.allowed_crawl_hosts = self._www_equivalent_hosts(self.primary_hostname)
        self.allowed_crawl_netlocs = self._allowed_crawl_netlocs(parsed_start_url)

    @staticmethod
    def _www_equivalent_hosts(host: str) -> set[str]:
        if not host:
            return set()
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            return {host}
        if ":" in host:
            return {host}
        if host.startswith("www."):
            return {host, host.removeprefix("www.")}
        return {host, f"www.{host}"}

    @staticmethod
    def _format_netloc(host: str, port: int | None = None) -> str:
        formatted_host = f"[{host}]" if ":" in host else host
        return f"{formatted_host}:{port}" if port is not None else formatted_host

    def _allowed_crawl_netlocs(self, parsed_start_url) -> set[str]:  # noqa: ANN001
        if parsed_start_url.port is not None:
            return {self._format_netloc(host, parsed_start_url.port) for host in self.allowed_crawl_hosts}

        netlocs = {self._format_netloc(host) for host in self.allowed_crawl_hosts}
        for default_port in (80, 443):
            netlocs.update(self._format_netloc(host, default_port) for host in self.allowed_crawl_hosts)
        return netlocs

    def _is_allowed_crawl_target(self, parsed) -> bool:  # noqa: ANN001
        return parsed.netloc.lower() in self.allowed_crawl_netlocs

    async def _load_robots_rules(self, session: aiohttp.ClientSession) -> float:
        """Fetch robots.txt once per allowed crawl host; return the capped crawl-delay."""
        parsed_start = parse_http_url(self.start_url)
        scheme = parsed_start.scheme.lower()
        for host in sorted(self.allowed_crawl_hosts):
            netloc = self._format_netloc(host, parsed_start.port)
            self._robots_parsers[host] = await self._fetch_robots_parser(session, f"{scheme}://{netloc}/robots.txt")

        delays = [
            delay
            for parser in self._robots_parsers.values()
            if isinstance(parser, RobotFileParser) and (delay := parser.crawl_delay(ROBOTS_USER_AGENT)) is not None
        ]
        return min(float(max(delays)), self.max_robots_crawl_delay) if delays else 0.0

    async def _fetch_robots_parser(
        self, session: aiohttp.ClientSession, robots_url: str
    ) -> RobotFileParser | _RobotsUnreachable | None:
        """Fetch robots.txt through the SSRF-safe stack and classify it per RFC 9309 §2.3.1.

        2xx yields parsed rules; 4xx (unavailable) yields ``None``, which allows all;
        5xx, DNS failure, connection failure or timeout (unreachable) yields
        ``_RobotsUnreachable``, which disallows the whole host.

        RobotFileParser must never fetch on its own: its ``read()`` uses blocking
        urllib with no SSRF protection, so we feed it the body via ``parse()``.
        A URL-policy refusal (non-public address, off-host redirect, redirect limit,
        oversized body) allows all here: an unsafe seed host is surfaced by the seed
        page fetch itself, and every page fetch re-applies the same policy.
        """
        try:
            response = await fetch_text_with_safe_redirects(
                session,
                robots_url,
                headers={"User-Agent": CRAWLER_USER_AGENT},
                timeout=self.timeout,
                allowed_hosts=self.allowed_crawl_hosts,
                allowed_netlocs=self.allowed_crawl_netlocs,
            )
        except (UrlHostResolutionError, aiohttp.ClientError, TimeoutError) as e:
            reason = str(e) or type(e).__name__
            logger.warning(f"Could not reach {robots_url} ({reason}); treating the host as disallowed")
            return _RobotsUnreachable(robots_url, reason)
        except UnsafeUrlError as e:
            logger.warning(f"Refused to fetch {robots_url} ({e}); crawling without robots.txt rules")
            return None

        if 200 <= response.status < 300:
            parser = RobotFileParser()
            parser.parse(response.text.splitlines())
            return parser
        if 400 <= response.status < 500:
            logger.info(f"No robots.txt at {robots_url} (HTTP {response.status}); crawling without robots.txt rules")
            return None
        logger.warning(f"Fetching {robots_url} failed (HTTP {response.status}); treating the host as disallowed")
        return _RobotsUnreachable(robots_url, f"HTTP {response.status}")

    def _robots_rules_for(self, parsed) -> RobotFileParser | _RobotsUnreachable | None:  # noqa: ANN001
        return self._robots_parsers.get((parsed.hostname or "").rstrip(".").lower())

    def _robots_allows(self, parsed) -> bool:  # noqa: ANN001
        rules = self._robots_rules_for(parsed)
        if isinstance(rules, _RobotsUnreachable):
            return False
        return rules is None or rules.can_fetch(ROBOTS_USER_AGENT, parsed.geturl())

    def _should_crawl_url(self, url: str, depth: int) -> bool:
        """Determine if a URL should be crawled."""
        if url in self.visited_urls:
            return False

        if depth > self.max_depth:
            return False

        try:
            parsed = parse_http_url(url)
        except UnsafeUrlError:
            return False

        if not self._is_allowed_crawl_target(parsed):
            return False

        if not self._robots_allows(parsed):
            return False

        # Skip common non-content URLs
        path_lower = parsed.path.lower()
        if any(path_lower.endswith(ext) for ext in [".pdf", ".jpg", ".jpeg", ".png", ".gif", ".css", ".js", ".ico"]):
            return False

        # Check exclude patterns
        if self.exclude_patterns:
            for pattern in self.exclude_patterns:
                if pattern.lower() in url.lower():
                    return False

        # Check include patterns (if specified)
        return not self.include_patterns or any(pattern.lower() in url.lower() for pattern in self.include_patterns)

    def _extract_links(self, soup: BeautifulSoup, base_url: str) -> list[str]:
        """Extract normalized same-page links from already-fetched HTML."""
        links: list[str] = []
        seen: set[str] = set()

        for link in soup.find_all("a", href=True):
            href = link.get("href")
            if not isinstance(href, str) or not href.strip():
                continue

            full_url = urljoin(base_url, href)
            parsed = urlparse(full_url)
            # Cloudflare decodes these email links inline; they are not crawlable content pages.
            if parsed.path == "/cdn-cgi/l/email-protection":
                continue
            clean_url = parsed._replace(fragment="", query="").geturl()
            if clean_url in seen:
                continue

            seen.add(clean_url)
            links.append(clean_url)

        return links

    async def _fetch_page_content(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        raise_unsafe: bool = False,
    ) -> tuple[str, dict]:
        """Fetch and extract content from a single page."""
        try:
            safe_url = await assert_url_fetch_allowed(url)
            headers = {
                "User-Agent": CRAWLER_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.5",
                "Accept-Encoding": "gzip, deflate, br",
                "Connection": "keep-alive",
            }

            response = await fetch_text_with_safe_redirects(
                session,
                safe_url,
                headers=headers,
                timeout=self.timeout,
                allowed_hosts=self.allowed_crawl_hosts,
                allowed_netlocs=self.allowed_crawl_netlocs,
            )
            response_url = str(response.url)
            if response.status != 200:
                logger.warning(f"Failed to fetch {response_url}: HTTP {response.status}")
                return "", {
                    "url": response_url,
                    "status_code": response.status,
                    "error": f"HTTP {response.status}",
                    "depth": 0,
                    "success": False,
                }

            content = response.text
            soup = BeautifulSoup(content, "html.parser")
            crawl_links = self._extract_links(soup, response_url)

            # Extract metadata
            metadata = {
                "url": response_url,
                "status_code": response.status,
                "content_type": response.headers.get("content-type", ""),
                "content_length": len(content),
                "title": "",
                "description": "",
                "depth": 0,  # Will be set by caller
            }

            # Extract page metadata
            title_tag = soup.find("title")
            if title_tag:
                metadata["title"] = title_tag.get_text().strip()

            meta_description = soup.find("meta", attrs={"name": "description"})
            if meta_description:
                metadata["description"] = meta_description.get("content", "")

            text = extract_html_text(soup)
            metadata["success"] = True
            metadata["_crawl_links"] = crawl_links

            return text, metadata

        except UnsafeUrlError as e:
            if raise_unsafe:
                raise
            logger.warning(f"Skipping unsafe URL {url}: {e}")
            return "", {
                "url": url,
                "status_code": 0,
                "error": str(e),
                "depth": 0,
                "success": False,
            }
        except Exception as e:  # noqa: BLE001 — HTTP fetch; various network errors
            logger.error(f"Error fetching {url}: {e}")
            return "", {
                "url": url,
                "status_code": 0,
                "error": str(e),
                "depth": 0,
                "success": False,
            }

    async def _crawl_website(self) -> dict[str, tuple[str, dict]]:
        """Crawl the website and collect content from multiple pages."""
        results = {}

        # Initialize crawling queue
        self.urls_to_visit = [(self.start_url, 0)]  # (url, depth)

        connector = TCPConnector(resolver=PublicNetworkResolver())
        async with aiohttp.ClientSession(connector=connector) as session:
            robots_crawl_delay = await self._load_robots_rules(session)
            parsed_start = parse_http_url(self.start_url)
            seed_rules = self._robots_rules_for(parsed_start)
            if isinstance(seed_rules, _RobotsUnreachable):
                raise WebsiteIngestionError(
                    f"robots.txt for {self.primary_domain} could not be fetched ({seed_rules.reason}), so crawling "
                    f"is not allowed (RFC 9309 treats an unreachable robots.txt as disallowing the whole site). "
                    f"Try again once {seed_rules.robots_url} is reachable."
                )
            if not self._robots_allows(parsed_start):
                raise WebsiteIngestionError(
                    f"robots.txt on {self.primary_domain} disallows crawling {self.start_url} "
                    f"for user agent {ROBOTS_USER_AGENT}"
                )
            # Configured pacing, raised to the robots.txt crawl-delay (already capped).
            request_delay = max(self.delay_between_requests, robots_crawl_delay)

            while self.urls_to_visit and len(results) < self.max_pages:
                current_url, current_depth = self.urls_to_visit.pop(0)

                if not self._should_crawl_url(current_url, current_depth):
                    continue

                self.visited_urls.add(current_url)

                # Fetch page content
                is_seed_url = current_depth == 0 and current_url == self.start_url
                content, metadata = await self._fetch_page_content(session, current_url, raise_unsafe=is_seed_url)
                metadata["depth"] = current_depth
                fetched_url = metadata["url"]
                if fetched_url != current_url:
                    self.visited_urls.add(fetched_url)

                fetch_failed = metadata.get("success") is False or bool(metadata.get("error"))
                if fetch_failed:
                    self.crawl_errors.append(
                        {
                            "url": fetched_url,
                            "status_code": metadata["status_code"],
                            "error": metadata["error"],
                        }
                    )

                crawl_links = metadata.pop("_crawl_links", [])

                if content.strip():
                    results[fetched_url] = (content, metadata)

                # Link discovery is independent from document usability. A
                # failed seed fetch remains terminal, but later fetched HTML
                # may still lead the partial crawl to usable pages.
                can_queue_links = not (is_seed_url and fetch_failed)
                if can_queue_links and len(results) < self.max_pages and current_depth < self.max_depth:
                    for clean_url in crawl_links:
                        if self._should_crawl_url(clean_url, current_depth + 1):
                            self.urls_to_visit.append((clean_url, current_depth + 1))

                # Rate limiting - add delay between requests
                if self.urls_to_visit and request_delay > 0:
                    await asyncio.sleep(request_delay)

        return results

    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Crawl the website and yield Documents for each page.
        """
        self._reset_source_documents()

        logger.info(
            f"Starting website crawl for {self.start_url} (max_depth={self.max_depth}, max_pages={self.max_pages})"
        )

        # Crawl the website
        crawled_content = await self._crawl_website()

        logger.info(
            "Website crawl completed",
            event="knowledge.website.crawl_summary",
            data={
                "crawl_errors": len(self.crawl_errors),
                "extracted_pages": len(crawled_content),
            },
        )

        if not crawled_content:
            error = self.crawl_errors[0].get("error") if self.crawl_errors else "no website HTML content found"
            raise WebsiteIngestionError(str(error))

        logger.info(f"Crawled {len(crawled_content)} pages from {self.start_url}")

        # Step 2: Batch enrich all pages if configured (following same pattern as other sources).
        # _crawl_website only stores pages with non-blank extracted content.
        pages_to_process = [
            {"url": url, "content": content, "metadata": metadata}
            for url, (content, metadata) in crawled_content.items()
        ]

        try:
            await self._apply_batch_enrichment(
                pages_to_process,
                identifier_key="url",
                build_context=lambda page_data: {
                    "url": page_data["url"],
                    "source_type": "website",
                    "crawl_depth": page_data["metadata"].get("depth", 0),
                },
            )
        except EnrichmentFailedError as exc:
            # A page whose configured enrichment failed is a crawl error: the
            # build applies the same partial-crawl policy as to an unfetchable
            # page, and a refresh retries it.
            for url, error in exc.failures.items():
                self.crawl_errors.append(
                    {
                        "url": url,
                        "status_code": crawled_content[url][1]["status_code"],
                        "error": f"Metadata enrichment failed: {redact_text(error)}",
                    }
                )
            pages_to_process = [page for page in pages_to_process if page["url"] not in exc.failures]
            if not pages_to_process:
                raise WebsiteIngestionError(str(exc)) from exc

        # Step 3: Process and yield documents from enriched pages
        for page_data in pages_to_process:
            url = page_data["url"]
            content = page_data["content"]
            metadata = page_data["metadata"]
            # Prepare metadata for chunking. Enrichment merged its fields into
            # `metadata`, so pass everything through except per-fetch bookkeeping,
            # which stays in the crawl layer. `content_length` flows through: KB
            # document listings read it from chunk metadata for document size.
            chunking_metadata = {
                "source_file": url,
                "source_type": "website",
                "url": url,
                "website_start_url": self.start_url,
                "crawl_depth": metadata.get("depth", 0),
                **{k: v for k, v in metadata.items() if k not in {"success", "status_code"}},
            }

            # Merge user-supplied metadata
            chunking_metadata.update(self.kb_metadata)

            # The loader owns the normalized extraction. Publish it before
            # chunking, and keep its identity authoritative over enrichment or
            # caller-supplied metadata.
            chunking_metadata["source_file"] = url
            self._record_source_document(url, content)

            enhanced_chunks = await self.chunker.chunk_text_with_metadata(content, chunking_metadata)

            for enhanced_doc in enhanced_chunks:
                # Convert to base Document format for compatibility
                document_id = enhanced_doc.metadata.get("url") or url

                yield Document(
                    id=enhanced_doc.id,
                    content=enhanced_doc.content,
                    metadata={
                        **enhanced_doc.metadata,
                        "document_id": document_id,
                        "chunking_strategy": self.chunking_config.strategy.value,
                        "token_count": enhanced_doc.token_count,
                        "character_count": enhanced_doc.character_count,
                    },
                )

            logger.info(f"Processed page {url} into {len(enhanced_chunks)} chunks (depth: {metadata.get('depth', 0)})")

        logger.info(f"Completed website crawling for {self.start_url}")
