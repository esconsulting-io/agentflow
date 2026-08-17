from collections.abc import AsyncGenerator

import aiohttp
from aiohttp import TCPConnector
from bs4 import BeautifulSoup

from framework.knowledge.base import BaseKnowledgeSource, Document
from framework.knowledge.chunking import ChunkingConfig
from framework.knowledge.sources.html_text import extract_html_text
from framework.knowledge.sources.url_safety import (
    PublicNetworkResolver,
    UnsafeUrlError,
    fetch_text_with_safe_redirects,
    parse_http_url,
)
from framework.logging.enhanced_logger import get_logger

# Framework logger: the bare stdlib module logger has no handler under the
# app's logging config, so its records never reach output.
logger = get_logger()


class UrlKnowledgeSource(BaseKnowledgeSource):
    """
    A knowledge source that loads and chunks text from URLs using enhanced chunking strategies.
    """

    def __init__(
        self,
        urls: list[str],
        chunking_config: ChunkingConfig,
        enrichment_schema=None,
        kb_metadata: dict | None = None,
    ):
        self.urls = [parse_http_url(url).geturl() for url in urls]
        self._initialize_source(chunking_config, enrichment_schema, kb_metadata)

    async def _fetch_url_content(self, session: aiohttp.ClientSession, url: str) -> tuple[str, dict]:
        """Fetches content from a URL and returns text with metadata."""
        try:
            response = await fetch_text_with_safe_redirects(session, url)
            if response.status != 200:
                logger.warning(f"Failed to fetch {response.url}: HTTP {response.status}")
                return "", {}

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
                "keywords": "",
                "author": "",
                "published_date": "",
            }

            # Extract page metadata
            title_tag = soup.find("title")
            if title_tag:
                metadata["title"] = title_tag.get_text().strip()

            # Meta tags
            meta_description = soup.find("meta", attrs={"name": "description"})
            if meta_description:
                metadata["description"] = meta_description.get("content", "")

            meta_keywords = soup.find("meta", attrs={"name": "keywords"})
            if meta_keywords:
                metadata["keywords"] = meta_keywords.get("content", "")

            meta_author = soup.find("meta", attrs={"name": "author"})
            if meta_author:
                metadata["author"] = meta_author.get("content", "")

            extraction = extract_html_text(soup)
            metadata["html_extraction"] = {
                "candidate_block_count": extraction.candidate_block_count,
                "duplicate_block_count": extraction.duplicate_block_count,
                "duplicate_block_ratio": extraction.duplicate_block_ratio,
            }
            return extraction.text, metadata

        except UnsafeUrlError:
            raise
        except Exception as e:  # noqa: BLE001 — HTTP fetch; various network errors
            logger.error(f"Error fetching {url}: {e}")
            return "", {}

    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Fetches content from URLs, chunks using enhanced strategies, and yields Documents with batch enrichment.
        """
        self._reset_source_documents()

        # Step 1: Fetch all URLs and prepare metadata
        urls_to_process = []

        connector = TCPConnector(resolver=PublicNetworkResolver())
        async with aiohttp.ClientSession(connector=connector) as session:
            for url in self.urls:
                try:
                    # Fetch content asynchronously
                    content, url_metadata = await self._fetch_url_content(session, url)

                    if not content.strip():
                        logger.warning(f"No text content found at URL {url}. Skipping.")
                        continue

                    # Prepare metadata for chunking. Pass the extracted page
                    # metadata through except per-fetch bookkeeping, which
                    # stays in the fetch layer (same contract as website.py).
                    chunking_metadata = {
                        "source_file": url,
                        "source_type": "html",
                        "url": url,
                        **{k: v for k, v in url_metadata.items() if k not in {"status_code", "html_extraction"}},
                    }

                    # Merge user-supplied metadata
                    chunking_metadata.update(self.kb_metadata)

                    urls_to_process.append(
                        {
                            "url": url,
                            "content": content,
                            "metadata": chunking_metadata,
                        }
                    )

                except UnsafeUrlError:
                    raise
                except Exception as e:  # noqa: BLE001 — per-URL isolation; continue to next URL
                    logger.error(f"Error fetching URL {url}: {e}")
                    continue

        # Step 2: Batch enrich all URLs if configured
        await self._apply_batch_enrichment(
            urls_to_process,
            identifier_key="url",
            build_context=lambda url_data: {"url": url_data["url"], "source_type": "html"},
        )

        # Step 3: Chunk and yield documents
        for url_data in urls_to_process:
            try:
                source_file = url_data["url"]
                self._record_source_document(source_file, url_data["content"])

                # Split content into enhanced chunks. file_path=None: URLs are
                # not files, and running the file metadata extractor on one
                # yields junk (file_size 0, empty keywords clobbering the
                # page's keywords meta tag) — same contract as website.py.
                enhanced_chunks = await self.chunker.chunk_text_with_metadata(
                    url_data["content"],
                    None,
                    {**url_data["metadata"], "source_file": source_file},
                    enable_llm_enrichment=False,
                )

                for enhanced_doc in enhanced_chunks:
                    # Convert to base Document format for compatibility
                    yield Document(
                        id=enhanced_doc.id,
                        content=enhanced_doc.content,
                        metadata={
                            **enhanced_doc.metadata,
                            "chunking_strategy": self.chunking_config.strategy.value,
                            "token_count": enhanced_doc.token_count,
                            "character_count": enhanced_doc.character_count,
                        },
                    )

            except Exception as e:  # noqa: BLE001 — per-URL isolation; continue to next URL
                logger.error(f"Error processing URL {url_data['url']}: {e}")
                continue
