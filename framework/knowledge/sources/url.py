import logging
from collections.abc import AsyncGenerator

import aiohttp
from bs4 import BeautifulSoup

from framework.knowledge.base import BaseKnowledgeSource, Document
from framework.knowledge.chunking import ChunkingConfig, DocumentSplitter

logger = logging.getLogger(__name__)


class UrlKnowledgeSource(BaseKnowledgeSource):
    """
    A knowledge source that loads and chunks text from URLs using enhanced chunking strategies.
    """

    def __init__(
        self,
        urls: list[str],
        chunking_config: ChunkingConfig,
        enable_llm_enrichment: bool = False,
        enrichment_schema=None,
        kb_metadata: dict | None = None,
    ):
        self.urls = urls
        self.enable_llm_enrichment = enable_llm_enrichment
        self.enrichment_schema = enrichment_schema
        self.kb_metadata = kb_metadata or {}
        self.chunking_config = chunking_config
        self.chunker = DocumentSplitter.create_chunker(chunking_config)

    async def _fetch_url_content(self, session: aiohttp.ClientSession, url: str) -> tuple[str, dict]:
        """Fetches content from a URL and returns text with metadata."""
        try:
            async with session.get(url) as response:
                if response.status != 200:
                    logger.warning(f"Failed to fetch {url}: HTTP {response.status}")
                    return "", {}

                content = await response.text()
                soup = BeautifulSoup(content, "html.parser")

                # Extract metadata
                metadata = {
                    "url": url,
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

                # Remove unwanted elements
                for element in soup(["script", "style", "nav", "footer", "header", "aside"]):
                    element.decompose()

                # Extract main content with structure
                text_parts = []

                # Add title if available
                if metadata["title"]:
                    text_parts.append(f"# {metadata['title']}\n\n")

                # Extract headings and content
                for element in soup.find_all(
                    [
                        "h1",
                        "h2",
                        "h3",
                        "h4",
                        "h5",
                        "h6",
                        "p",
                        "div",
                        "article",
                        "section",
                    ]
                ):
                    text = element.get_text().strip()
                    if not text:
                        continue

                    # Format headings
                    if element.name.startswith("h"):
                        level = int(element.name[1])
                        text_parts.append(f"\n{'#' * level} {text}\n\n")
                    elif len(text) > 20:  # Only include substantial paragraphs
                        text_parts.append(f"{text}\n\n")

                # If no structured content found, fall back to all text
                if not text_parts:
                    text_parts.append(soup.get_text())

                return "\n".join(text_parts), metadata

        except Exception as e:
            logger.error(f"Error fetching {url}: {e}")
            return "", {}

    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Fetches content from URLs, chunks using enhanced strategies, and yields Documents with batch enrichment.
        """
        # Step 1: Fetch all URLs and prepare metadata
        urls_to_process = []
        
        async with aiohttp.ClientSession() as session:
            for url in self.urls:
                try:
                    # Fetch content asynchronously
                    content, url_metadata = await self._fetch_url_content(session, url)

                    if not content.strip():
                        logger.warning(f"No text content found at URL {url}. Skipping.")
                        continue

                    # Prepare metadata for chunking
                    chunking_metadata = {
                        "source_file": url,
                        "source_type": "html",
                        "url": url,
                        **url_metadata,  # Include URL-specific metadata
                    }

                    # Merge user-supplied metadata
                    if self.kb_metadata:
                        chunking_metadata.update(self.kb_metadata)

                    urls_to_process.append({
                        "url": url,
                        "content": content,
                        "metadata": chunking_metadata,
                    })

                except Exception as e:
                    logger.error(f"Error fetching URL {url}: {e}")
                    continue

        # Step 2: Batch enrich all URLs if configured
        if self.enrichment_schema and urls_to_process:
            try:
                from framework.knowledge.enrichment import EnrichmentProcessor
                
                processor = EnrichmentProcessor(self.enrichment_schema)
                
                # Prepare batch items: (content, context) tuples
                batch_items = [
                    (
                        url_data["content"],
                        {"url": url_data["url"], "source_type": "html"}
                    )
                    for url_data in urls_to_process
                ]
                
                # Batch enrich in parallel
                enrichment_results = await processor.enrich_batch(batch_items)
                
                # Apply enrichment results to metadata
                for url_data, result in zip(urls_to_process, enrichment_results):
                    if result["success"]:
                        url_data["metadata"].update(result["metadata"])
                    else:
                        logger.warning(f"Enrichment failed for {url_data['url']}: {result.get('warnings', [])}")
                        
            except Exception as e:
                logger.warning(f"Batch enrichment failed, skipping: {e}")

        # Step 3: Chunk and yield documents
        for url_data in urls_to_process:
            try:
                # Split content into enhanced chunks
                enhanced_chunks = await self.chunker.chunk_text_with_metadata(
                    url_data["content"],
                    url_data["url"],
                    url_data["metadata"],
                    enable_llm_enrichment=self.enable_llm_enrichment,
                )

                for enhanced_doc in enhanced_chunks:
                    # Convert to base Document format for compatibility
                    yield Document(
                        id=enhanced_doc.id,
                        content=enhanced_doc.content,
                        metadata={
                            **enhanced_doc.metadata,
                            "chunk_quality": (
                                enhanced_doc.quality_metrics.dict() if enhanced_doc.quality_metrics else None
                            ),
                            "chunking_strategy": self.chunking_config.strategy.value,
                            "token_count": (
                                enhanced_doc.quality_metrics.token_count if enhanced_doc.quality_metrics else None
                            ),
                            "character_count": (
                                enhanced_doc.quality_metrics.character_count
                                if enhanced_doc.quality_metrics
                                else None
                            ),
                        },
                    )

            except Exception as e:
                logger.error(f"Error processing URL {url_data['url']}: {e}")
                continue
