# pyright: reportOptionalMemberAccess=false
import asyncio
from collections.abc import AsyncGenerator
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
from framework.knowledge.sources.url_safety import (
    PublicNetworkResolver,
    UnsafeUrlError,
    assert_url_fetch_allowed,
    fetch_text_with_safe_redirects,
    parse_http_url,
)

logger = logging.getLogger(__name__)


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
        self.enrichment_schema = enrichment_schema
        self.kb_metadata = kb_metadata or {}
        self.chunking_config = chunking_config
        self.chunker = DocumentSplitter.create_chunker(chunking_config)

        # Crawling state
        self.visited_urls: set[str] = set()
        self.urls_to_visit: list[tuple[str, int]] = []  # (url, depth)
        self.crawled_pages: dict[str, dict] = {}  # url -> metadata
        self.crawl_errors: list[dict[str, str | int]] = []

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
        text_parts = []

        # Add page title
        title_tag = soup.find("title")
        if title_tag:
            title = title_tag.get_text().strip()
            if title:
                text_parts.append(f"# {title}\n\n")

        # Extract structured content
        for element in main_content.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p", "div", "section"]):
            text = element.get_text().strip()
            if not text or len(text) < 10:  # Skip very short text blocks
                continue

            # Format headings
            if element.name.startswith("h"):
                level = int(element.name[1])
                text_parts.append(f"{'#' * level} {text}\n\n")
            elif len(text) > 50:  # Substantial content
                text_parts.append(f"{text}\n\n")

        # If no structured content found, extract all readable text
        if not text_parts:
            text_parts.append(main_content.get_text(separator="\n\n"))

        return "\n".join(text_parts).strip()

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
            if response.status != 200:
                logger.warning(f"Failed to fetch {response.url}: HTTP {response.status}")
                return "", {
                    "url": response.url,
                    "status_code": response.status,
                    "error": f"HTTP {response.status}",
                    "depth": 0,
                    "success": False,
                }

            content = response.text
            soup = BeautifulSoup(content, "html.parser")

            # Extract metadata
            metadata = {
                "url": response.url,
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

            # Extract main content
            main_content = self._extract_main_content(soup, response.url)

            # Add success indicator
            metadata["success"] = True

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
                fetched_url = metadata.get("url", current_url)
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

                if content.strip():
                    results[fetched_url] = (content, metadata)

                    # Only extract links if we haven't reached our page limit
                    if len(results) < self.max_pages and current_depth < self.max_depth:
                        try:
                            safe_current_url = await assert_url_fetch_allowed(current_url)
                            response = await fetch_text_with_safe_redirects(
                                session,
                                safe_current_url,
                                timeout=self.timeout,
                                allowed_hosts=self.allowed_crawl_hosts,
                                allowed_netlocs=self.allowed_crawl_netlocs,
                            )
                            if response.status == 200:
                                soup = BeautifulSoup(response.text, "html.parser")

                                # Extract and queue new URLs
                                for link in soup.find_all("a", href=True):
                                    href = link["href"]
                                    full_url = urljoin(response.url, href)

                                    # Clean up the URL
                                    parsed = urlparse(full_url)
                                    clean_url = parsed._replace(fragment="", query="").geturl()

                                    if self._should_crawl_url(clean_url, current_depth + 1):
                                        self.urls_to_visit.append((clean_url, current_depth + 1))
                        except Exception as e:  # noqa: BLE001 — link extraction; skip on parse errors
                            logger.warning(f"Error extracting links from {current_url}: {e}")
                            self.crawl_errors.append(
                                {
                                    "url": str(current_url),
                                    "status_code": 0,
                                    "error": f"link extraction failed: {e}",
                                }
                            )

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

        logger.info(f"Crawled {len(crawled_content)} pages from {self.start_url}")

        # Step 2: Batch enrich all pages if configured (following same pattern as other sources)
        pages_to_process = []
        for url, (content, metadata) in crawled_content.items():
            if content.strip():
                pages_to_process.append({"url": url, "content": content, "metadata": metadata})

        if self.enrichment_schema and pages_to_process:
            try:
                from framework.knowledge.enrichment import EnrichmentProcessor

                processor = EnrichmentProcessor(self.enrichment_schema)

                # Prepare batch items: (content, context) tuples
                batch_items = [
                    (
                        page_data["content"],
                        {
                            "url": page_data["url"],
                            "source_type": "website",
                            "crawl_depth": page_data["metadata"].get("depth", 0),
                        },
                    )
                    for page_data in pages_to_process
                ]

                # Batch enrich in parallel
                enrichment_results = await processor.enrich_batch(batch_items)

                # Apply enrichment results to metadata
                for page_data, result in zip(pages_to_process, enrichment_results, strict=False):
                    if result["success"]:
                        page_data["metadata"].update(result["metadata"])
                        logger.info(f"Enriched {page_data['url']} with: {list(result['metadata'].keys())}")
                    else:
                        logger.warning(f"Enrichment failed for {page_data['url']}: {result.get('warnings', [])}")

            except Exception as e:  # noqa: BLE001 — LLM enrichment; skip batch on failure
                logger.warning(f"Batch enrichment failed, skipping: {e}")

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
                enable_llm_enrichment=bool(self.enrichment_schema),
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
