# pyright: reportOptionalMemberAccess=false
import asyncio
from collections.abc import AsyncGenerator
from enum import StrEnum
import ipaddress
import logging
from urllib.parse import urljoin, urlparse

import aiohttp
from aiohttp import TCPConnector
from bs4 import BeautifulSoup

from framework.knowledge.base import BaseKnowledgeSource, Document
from framework.knowledge.chunking import (
    ChunkingConfig,
    DocumentSplitter,
)
from framework.knowledge.sources.browserless import (
    BrowserlessRenderer,
    WebsiteRenderedContentError,
    WebsiteRenderError,
)
from framework.knowledge.sources.url_safety import (
    PublicNetworkResolver,
    UnsafeUrlError,
    assert_url_fetch_allowed,
    fetch_text_with_safe_redirects,
    parse_http_url,
)
from framework.observability.metrics import safe_increment

logger = logging.getLogger(__name__)


class ContentAssessment(StrEnum):
    SUFFICIENT = "sufficient"
    RENDER_REQUIRED = "render_required"
    INSUFFICIENT = "insufficient"


class WebsiteIngestionError(RuntimeError):
    """Website crawling completed without any substantive documents."""


class WebsiteKnowledgeSource(BaseKnowledgeSource):
    """
    A knowledge source that intelligently crawls and scrapes websites
    """

    def __init__(
        self,
        url: str,
        max_depth: int = 3,
        max_pages: int = 20,
        chunking_config: ChunkingConfig | None = None,
        # Rate limiting
        delay_between_requests: float = 1.0,
        # Content filtering
        exclude_patterns: list[str] | None = None,
        include_patterns: list[str] | None = None,
        enrichment_schema=None,
        kb_metadata: dict | None = None,
        timeout: int = 30,
        user_agent: str = "Mozilla/5.0 (compatible; AgentFlowBot/1.0)",
        renderer: BrowserlessRenderer | None = None,
    ):
        parsed_start_url = parse_http_url(url)
        self.start_url = parsed_start_url.geturl()
        self.max_depth = max_depth
        self.max_pages = max_pages
        self.delay_between_requests = max(0.0, float(delay_between_requests))
        self.exclude_patterns = exclude_patterns or []
        self.include_patterns = include_patterns or []
        self.timeout = timeout
        self.user_agent = user_agent
        self.renderer = renderer
        self.enrichment_schema = enrichment_schema
        self.kb_metadata = kb_metadata or {}
        self.chunking_config = chunking_config
        self.chunker = DocumentSplitter.create_chunker(chunking_config)

        # Crawling state
        self.visited_urls: set[str] = set()
        self.urls_to_visit: list[tuple[str, int]] = []  # (url, depth)
        self.crawled_pages: dict[str, dict] = {}  # url -> metadata
        self.crawl_errors: list[dict[str, str | int]] = []
        self.fetch_mode_counts = {"static": 0, "rendered": 0}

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

    def _should_crawl_url(self, url: str, depth: int) -> bool:
        """Determine if a URL should be crawled."""
        if url in self.visited_urls:
            return False

        if depth > self.max_depth:
            return False

        if len(self.crawled_pages) >= self.max_pages:
            return False

        try:
            parsed = parse_http_url(url)
        except UnsafeUrlError:
            return False

        if not self._is_allowed_crawl_target(parsed):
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

    def _extract_main_content(self, soup: BeautifulSoup, _url: str) -> str:
        """Extract the main content from a webpage."""
        # Remove unwanted elements
        for element in soup(["script", "style", "nav", "footer", "header", "aside", "noscript"]):
            element.decompose()

        # Try to find main content areas
        main_content = None

        # Priority order for content extraction
        content_selectors = [
            "main",
            "article",
            '[role="main"]',
            ".content",
            ".main-content",
            ".post-content",
            ".entry-content",
            "#content",
            "#main",
        ]

        for selector in content_selectors:
            element = soup.select_one(selector)
            if element:
                main_content = element
                break

        # Fallback to body if no main content found
        if not main_content:
            main_content = soup.body or soup

        # Extract text with structure preservation
        title_parts: list[str] = []
        body_parts: list[str] = []

        # Add page title
        title_tag = soup.find("title")
        if title_tag:
            title = title_tag.get_text().strip()
            if title:
                title_parts.append(f"# {title}\n\n")

        # Extract structured content
        for element in main_content.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p", "div", "section"]):
            text = element.get_text().strip()
            if not text or len(text) < 10:  # Skip very short text blocks
                continue

            # Format headings
            if element.name.startswith("h"):
                level = int(element.name[1])
                body_parts.append(f"{'#' * level} {text}\n\n")
            elif len(text) > 50:  # Substantial content
                body_parts.append(f"{text}\n\n")

        # If no structured content found, extract all readable text
        if not body_parts:
            fallback_text = main_content.get_text(separator="\n\n").strip()
            if fallback_text:
                body_parts.append(fallback_text)

        return "\n".join([*title_parts, *body_parts]).strip()

    @staticmethod
    def _assess_content(soup: BeautifulSoup) -> tuple[ContentAssessment, str]:
        """Classify body usefulness without treating title or metadata as content."""
        assessment_soup = BeautifulSoup(str(soup), "html.parser")
        for element in assessment_soup(
            ["script", "style", "nav", "footer", "header", "aside", "noscript", "title", "meta", "a"]
        ):
            element.decompose()

        body = assessment_soup.body or assessment_soup
        plain_text = " ".join(body.get_text(" ", strip=True).split())

        mount_selectors = ("#root", "#app", "#__next", "#__nuxt", "[data-reactroot]")
        app_mounts = [mount for selector in mount_selectors if (mount := soup.select_one(selector)) is not None]
        mount_text = " ".join(" ".join(mount.get_text(" ", strip=True).split()) for mount in app_mounts).strip()
        has_executable_script = any(
            script.get("src") or str(script.get("type") or "").lower() == "module" for script in soup.find_all("script")
        )
        placeholder_text = mount_text.lower().rstrip(".!…") in {"loading", "please wait"}
        if app_mounts and has_executable_script and (not plain_text or placeholder_text):
            return ContentAssessment.RENDER_REQUIRED, "empty_app_mount"

        if plain_text:
            return ContentAssessment.SUFFICIENT, "substantive_body"

        return ContentAssessment.INSUFFICIENT, "no_substantive_body"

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
                "User-Agent": self.user_agent,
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
            content_assessment, assessment_reason = self._assess_content(soup)
            fetch_mode = "static"

            if content_assessment is ContentAssessment.RENDER_REQUIRED:
                safe_increment(
                    "knowledge.website.fetch",
                    tags=["outcome:fallback_requested", f"reason:{assessment_reason}"],
                )
                try:
                    if self.renderer is None:
                        self.renderer = BrowserlessRenderer.from_settings()
                    rendered = await self.renderer.render(
                        response_url,
                        allowed_hosts=self.allowed_crawl_hosts,
                        allowed_netlocs=self.allowed_crawl_netlocs,
                    )
                except WebsiteRenderError as e:
                    return "", {
                        "url": response_url,
                        "status_code": 0,
                        "error": str(e),
                        "depth": 0,
                        "success": False,
                        "fetch_mode": "rendered",
                        "render_fallback_reason": assessment_reason,
                        "_crawl_links": crawl_links,
                    }

                response_url = rendered.final_url
                content = rendered.html
                soup = BeautifulSoup(content, "html.parser")
                crawl_links = self._extract_links(soup, response_url)
                content_assessment, rendered_reason = self._assess_content(soup)
                fetch_mode = "rendered"
                if content_assessment is not ContentAssessment.SUFFICIENT:
                    safe_increment(
                        "knowledge.website.fetch",
                        tags=["outcome:rendered_insufficient", f"reason:{assessment_reason}"],
                    )
                    error = WebsiteRenderedContentError("Rendered website did not contain substantive content")
                    return "", {
                        "url": response_url,
                        "status_code": rendered.target_status,
                        "error": str(error),
                        "depth": 0,
                        "success": False,
                        "fetch_mode": fetch_mode,
                        "render_fallback_reason": assessment_reason,
                        "content_assessment_reason": rendered_reason,
                        "_crawl_links": crawl_links,
                    }

            # Extract metadata
            metadata = {
                "url": response_url,
                "status_code": response.status,
                "content_type": response.headers.get("content-type", ""),
                "content_length": len(content),
                "title": "",
                "description": "",
                "depth": 0,  # Will be set by caller
                "fetch_mode": fetch_mode,
            }
            if fetch_mode == "rendered":
                metadata["render_fallback_reason"] = assessment_reason

            # Extract page metadata
            title_tag = soup.find("title")
            if title_tag:
                metadata["title"] = title_tag.get_text().strip()

            meta_description = soup.find("meta", attrs={"name": "description"})
            if meta_description:
                metadata["description"] = meta_description.get("content", "")

            # Extract main content
            main_content = (
                self._extract_main_content(soup, response_url)
                if content_assessment is ContentAssessment.SUFFICIENT
                else ""
            )

            # Add success indicator
            metadata["success"] = True
            metadata["_crawl_links"] = crawl_links
            metadata["_content_assessment"] = content_assessment.value
            metadata["_content_assessment_reason"] = assessment_reason

            return main_content, metadata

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
            while self.urls_to_visit and len(results) < self.max_pages:
                current_url, current_depth = self.urls_to_visit.pop(0)

                if not self._should_crawl_url(current_url, current_depth):
                    continue

                self.visited_urls.add(current_url)

                # Fetch page content
                is_seed_url = current_depth == 0 and current_url == self.start_url
                content, metadata = await self._fetch_page_content(session, current_url, raise_unsafe=is_seed_url)
                metadata["depth"] = current_depth
                fetched_url = str(metadata.get("url") or current_url)
                if fetched_url != current_url:
                    self.visited_urls.add(fetched_url)

                if metadata.get("success") is False or metadata.get("error"):
                    self.crawl_errors.append(
                        {
                            "url": str(fetched_url),
                            "status_code": int(metadata.get("status_code") or 0),
                            "error": str(metadata.get("error") or "fetch failed"),
                        }
                    )

                crawl_links = metadata.pop("_crawl_links", [])
                metadata.pop("_content_assessment", None)
                metadata.pop("_content_assessment_reason", None)

                if content.strip():
                    results[fetched_url] = (content, metadata)
                    fetch_mode = str(metadata.get("fetch_mode") or "static")
                    self.fetch_mode_counts[fetch_mode] = self.fetch_mode_counts.get(fetch_mode, 0) + 1
                    safe_increment("knowledge.website.fetch", tags=[f"outcome:{fetch_mode}_success"])

                # Link discovery is independent from document usability. A
                # failed seed render remains terminal, but later fetched HTML
                # may still lead the partial crawl to usable pages.
                can_queue_links = not (is_seed_url and (metadata.get("success") is False or metadata.get("error")))
                if can_queue_links and len(results) < self.max_pages and current_depth < self.max_depth:
                    for clean_url in crawl_links:
                        if self._should_crawl_url(clean_url, current_depth + 1):
                            self.urls_to_visit.append((clean_url, current_depth + 1))

                # Rate limiting - add delay between requests
                if self.urls_to_visit and self.delay_between_requests > 0:
                    await asyncio.sleep(self.delay_between_requests)

        return results

    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Crawl the website and yield Documents for each page.
        """
        logger.info(
            f"Starting website crawl for {self.start_url} (max_depth={self.max_depth}, max_pages={self.max_pages})"
        )

        # Crawl the website
        crawled_content = await self._crawl_website()

        logger.info(
            "Website crawl completed",
            extra={
                "event": "knowledge.website.crawl_summary",
                "data": {
                    "static_pages": self.fetch_mode_counts["static"],
                    "rendered_pages": self.fetch_mode_counts["rendered"],
                    "crawl_errors": len(self.crawl_errors),
                    "substantive_pages": len(crawled_content),
                },
            },
        )

        if not crawled_content:
            error = self.crawl_errors[0].get("error") if self.crawl_errors else "no substantive website content found"
            raise WebsiteIngestionError(str(error))

        logger.info(f"Crawled {len(crawled_content)} pages from {self.start_url}")

        # Step 2: Batch enrich all pages if configured (following same pattern as other sources)
        pages_to_process = []
        for url, (content, metadata) in crawled_content.items():
            if content.strip():
                pages_to_process.append({"url": url, "content": content, "metadata": metadata})

        await self._apply_batch_enrichment(
            pages_to_process,
            identifier_key="url",
            build_context=lambda page_data: {
                "url": page_data["url"],
                "source_type": "website",
                "crawl_depth": page_data["metadata"].get("depth", 0),
            },
        )

        # Step 3: Process and yield documents from enriched pages
        for page_data in pages_to_process:
            url = page_data["url"]
            content = page_data["content"]
            metadata = page_data["metadata"]
            # Prepare metadata for chunking (now includes enriched metadata)
            chunking_metadata = {
                "source_file": url,
                "source_type": "website",
                "url": url,
                "website_start_url": self.start_url,
                "crawl_depth": metadata.get("depth", 0),
                **metadata,  # Include all extracted metadata (now including enriched fields)
            }

            # Ensure URL is preserved in the final metadata
            # This will be accessible in the final document metadata

            # Merge user-supplied metadata
            try:
                if self.kb_metadata:
                    chunking_metadata.update(self.kb_metadata)
            except Exception:  # noqa: BLE001 — metadata merge; non-critical
                pass

            # Split content into chunks
            # For URLs, we don't want to extract file metadata (since URLs aren't files)
            # So we pass None as file_path to skip file metadata extraction
            # But we still pass the chunking_metadata which contains the URL information
            enhanced_chunks = await self.chunker.chunk_text_with_metadata(
                content,
                None,  # Don't try to extract file metadata from URLs
                chunking_metadata,  # This contains URL information
                enable_llm_enrichment=False,
            )

            for enhanced_doc in enhanced_chunks:
                # Convert to base Document format for compatibility
                document_id = enhanced_doc.metadata.get("url") or enhanced_doc.metadata.get("source_file") or url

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
