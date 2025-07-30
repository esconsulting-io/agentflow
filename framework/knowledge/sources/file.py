import asyncio
import os
import uuid
import logging
from typing import List, AsyncGenerator
from langchain_text_splitters import RecursiveCharacterTextSplitter
from framework.knowledge.base import BaseKnowledgeSource, Document

logger = logging.getLogger(__name__)

class FileKnowledgeSource(BaseKnowledgeSource):
    """
    A knowledge source that loads and chunks text from local files.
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
            length_function=len,
            is_separator_regex=False,
        )

    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Reads files from the specified paths, chunks them, and yields Documents.
        """
        for file_path in self.paths:
            if not os.path.exists(file_path) or not os.path.isfile(file_path):
                logger.warning(f"Path {file_path} does not exist or is not a file. Skipping.")
                continue

            try:
                # Read file asynchronously
                loop = asyncio.get_running_loop()
                with open(file_path, "r", encoding="utf-8") as f:
                    content = await loop.run_in_executor(None, f.read)

                # Get file metadata
                file_mod_time = os.path.getmtime(file_path)

                # Split content into chunks
                chunks = self.text_splitter.split_text(content)

                for i, chunk_content in enumerate(chunks):
                    yield Document(
                        id=str(uuid.uuid4()),
                        content=chunk_content,
                        metadata={
                            "source_file": file_path,
                            "chunk_number": i + 1,
                            "total_chunks": len(chunks),
                            "last_modified": file_mod_time,
                        },
                    )
            except Exception as e:
                logger.error(f"Error processing file {file_path}: {e}") 