import asyncio
import uuid
from typing import List, AsyncGenerator
import httpx
from bs4 import BeautifulSoup
from langchain_text_splitters import RecursiveCharacterTextSplitter
from framework.agents.capabilities.knowledge.base import BaseKnowledgeSource, Document

class UrlKnowledgeSource(BaseKnowledgeSource):
    """
    A knowledge source that loads and chunks text from web URLs.
    """
    def __init__(
        self,
        urls: List[str],
        chunk_size: int = 1000,
        chunk_overlap: int = 200,
    ):
        self.urls = urls
        self.text_splitter = RecursiveCharacterTextSplitter(
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )

    async def _fetch_and_parse(self, client: httpx.AsyncClient, url: str) -> str:
        """Fetches content from a URL and parses it into clean text."""
        try:
            response = await client.get(url, follow_redirects=True)
            response.raise_for_status()
            
            # Use BeautifulSoup to parse HTML and extract text
            soup = BeautifulSoup(response.text, "html.parser")
            
            # Remove script and style elements
            for script_or_style in soup(["script", "style"]):
                script_or_style.decompose()
            
            # Get text, strip leading/trailing whitespace, and reduce multiple newlines
            text = soup.get_text()
            lines = (line.strip() for line in text.splitlines())
            chunks = (phrase.strip() for line in lines for phrase in line.split("  "))
            text = "\n".join(chunk for chunk in chunks if chunk)
            
            return text
        except httpx.HTTPStatusError as e:
            print(f"HTTP error fetching {url}: {e}")
        except Exception as e:
            print(f"Error processing URL {url}: {e}")
        return ""


    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Fetches web pages, extracts text, chunks it, and yields Documents.
        """
        async with httpx.AsyncClient() as client:
            tasks = [self._fetch_and_parse(client, url) for url in self.urls]
            contents = await asyncio.gather(*tasks)

            for i, text_content in enumerate(contents):
                if not text_content:
                    continue
                
                url = self.urls[i]
                chunks = self.text_splitter.split_text(text_content)

                for j, chunk_content in enumerate(chunks):
                    yield Document(
                        id=str(uuid.uuid4()),
                        content=chunk_content,
                        metadata={
                            "source_url": url,
                            "chunk_number": j + 1,
                        },
                    ) 