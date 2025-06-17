import asyncio
import os
import uuid
from typing import List, AsyncGenerator
import docx
from langchain_text_splitters import RecursiveCharacterTextSplitter
from framework.agents.capabilities.knowledge.base import BaseKnowledgeSource, Document

class DocxKnowledgeSource(BaseKnowledgeSource):
    """
    A knowledge source that loads text from DOCX files.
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

    async def _read_docx(self, file_path: str) -> str:
        """Reads a DOCX file and returns its text content."""
        def read_sync():
            doc = docx.Document(file_path)
            return "\n".join([para.text for para in doc.paragraphs])

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, read_sync)

    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Reads DOCX files, extracts text, chunks it, and yields Documents.
        """
        for file_path in self.paths:
            if not os.path.exists(file_path) or not os.path.isfile(file_path):
                print(f"Warning: DOCX path {file_path} does not exist. Skipping.")
                continue

            try:
                text_content = await self._read_docx(file_path)
                if not text_content:
                    continue

                file_mod_time = os.path.getmtime(file_path)
                chunks = self.text_splitter.split_text(text_content)

                for i, chunk_content in enumerate(chunks):
                    yield Document(
                        id=str(uuid.uuid4()),
                        content=chunk_content,
                        metadata={
                            "source_file": file_path,
                            "chunk_number": i + 1,
                            "last_modified": file_mod_time,
                        },
                    )
            except Exception as e:
                print(f"Error processing DOCX file {file_path}: {e}") 