import asyncio
import os
import uuid
from typing import List, AsyncGenerator
from pypdf import PdfReader
from langchain_text_splitters import RecursiveCharacterTextSplitter
from framework.agents.capabilities.knowledge.base import BaseKnowledgeSource, Document

class PdfKnowledgeSource(BaseKnowledgeSource):
    """
    A knowledge source that loads text from PDF files.
    """
    def __init__(
        self,
        paths: List[str],
        chunk_size: int = 1000,
        chunk_overlap: int = 200,
    ):
        self.paths = paths
        self.text_splitter = RecursiveCharacterTextSplitter(
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )

    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Reads PDFs, extracts text page by page, chunks it, and yields Documents.
        """
        for file_path in self.paths:
            if not os.path.exists(file_path) or not os.path.isfile(file_path):
                print(f"Warning: PDF path {file_path} does not exist. Skipping.")
                continue

            try:
                loop = asyncio.get_running_loop()
                reader = await loop.run_in_executor(None, PdfReader, file_path)
                
                file_mod_time = os.path.getmtime(file_path)

                for page_num, page in enumerate(reader.pages):
                    text = page.extract_text()
                    if not text:
                        continue
                    
                    chunks = self.text_splitter.split_text(text)
                    for i, chunk_content in enumerate(chunks):
                        yield Document(
                            id=str(uuid.uuid4()),
                            content=chunk_content,
                            metadata={
                                "source_file": file_path,
                                "page_number": page_num + 1,
                                "chunk_number": i + 1, # Chunk number within the page
                                "last_modified": file_mod_time,
                            },
                        )
            except Exception as e:
                print(f"Error processing PDF file {file_path}: {e}") 