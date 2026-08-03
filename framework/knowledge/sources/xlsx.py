"""
Excel Knowledge Source

Specialized knowledge source for Excel spreadsheets (.xlsx, .xls).
"""

from collections.abc import AsyncGenerator
import logging
import os
from pathlib import Path

from framework.knowledge.base import BaseKnowledgeSource, Document
from framework.knowledge.chunking import ChunkingConfig, DocumentSplitter
from framework.utils.timeout_utils import run_with_timeout

logger = logging.getLogger(__name__)


class ExcelKnowledgeSource(BaseKnowledgeSource):
    """
    Knowledge source for Excel files.

    Extracts content from .xlsx and .xls files including:
    - Worksheet data and structure
    - Headers and column information
    - Cell values and formulas
    - Sheet names and organization
    - Table structures and relationships
    """

    def __init__(
        self,
        paths: list[str],
        chunking_config: ChunkingConfig,
        enrichment_schema=None,
        kb_metadata: dict | None = None,
    ):
        self.paths = paths
        self.enrichment_schema = enrichment_schema
        self.kb_metadata = kb_metadata or {}
        self.chunking_config = chunking_config
        self.chunker = DocumentSplitter.create_chunker(chunking_config)

    async def _read_excel(
        self,
        file_path: str,
        max_rows: int | None = 1000,
        *,
        full_content: bool = False,
    ) -> tuple[str, dict]:
        """
        Reads an Excel file and returns its content with metadata.

        Requires pandas - will fail if not installed.

        Args:
            file_path: Path to the Excel file
            max_rows: Maximum rows to read per sheet (default 1000; None reads all rows)
            full_content: Include every loaded row and column instead of the ingestion preview
        """

        def read_sync() -> tuple[str, dict]:
            import pandas as pd

            # Read all sheets
            all_sheets = pd.read_excel(file_path, sheet_name=None, nrows=max_rows)

            content_parts = []
            metadata = {"sheet_count": len(all_sheets), "sheets": []}

            for sheet_name, df in all_sheets.items():
                # Skip empty sheets
                if df.empty:
                    continue

                sheet_metadata = {
                    "sheet_name": sheet_name,
                    "rows": len(df),
                    "columns": len(df.columns),
                    "column_names": list(df.columns),
                }

                # Convert DataFrame to readable text
                sheet_content = [f"\n=== SHEET: {sheet_name} ==="]
                sheet_content.append(f"Dimensions: {len(df)} rows × {len(df.columns)} columns")

                if not df.empty:
                    # Add column headers
                    sheet_content.append(f"Columns: {', '.join(map(str, df.columns))}")

                    sheet_content.append("\nData:" if full_content else "\nData preview:")

                    # Convert to string representation, handling various data types
                    rows = df if full_content else df.head(10)
                    df_str = rows.to_string(
                        index=True,
                        na_rep="",
                        max_cols=None if full_content else 20,
                        max_rows=None if full_content else 10,
                    )
                    sheet_content.append(df_str)

                    # Add summary statistics for numeric columns
                    numeric_cols = df.select_dtypes(include=["number"]).columns
                    if len(numeric_cols) > 0:
                        sheet_content.append("\nNumeric column summaries:")
                        for col in numeric_cols[:5]:  # Limit to first 5 numeric columns
                            series = df[col].dropna()
                            if len(series) > 0:
                                sheet_content.append(
                                    f"  {col}: min={series.min():.2f}, max={series.max():.2f}, mean={series.mean():.2f}"
                                )

                content_parts.append("\n".join(sheet_content))
                metadata["sheets"].append(sheet_metadata)

            content = "\n\n".join(content_parts)
            logger.debug(f"Extracted content from Excel: {len(content)} chars, {len(all_sheets)} sheets")

            return content, metadata

        return await run_with_timeout(
            read_sync,
            timeout_type="general",
            wrap_errors=False,
        )

    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Load and process Excel files with optional batch enrichment.
        """
        # Step 1: Load all files and prepare metadata
        files_to_process = []

        for file_path in self.paths:
            try:
                logger.info(f"Processing Excel file: {file_path}")

                # Read Excel content
                content, excel_metadata = await self._read_excel(file_path)
                if not content.strip():
                    logger.warning(f"No content extracted from {file_path}")
                    continue

                # Prepare metadata for chunking
                file_stat = os.stat(file_path)
                file_size = file_stat.st_size
                file_ext = Path(file_path).suffix.lower()

                chunking_metadata = {
                    "source_file": file_path,
                    "source_type": "excel",
                    "file_name": Path(file_path).name,
                    "file_size": file_size,
                    "file_extension": file_ext,
                    **excel_metadata,  # Include Excel-specific metadata
                }

                # Merge user-supplied metadata
                if self.kb_metadata:
                    chunking_metadata.update(self.kb_metadata)

                files_to_process.append(
                    {
                        "path": file_path,
                        "content": content,
                        "metadata": chunking_metadata,
                    }
                )

            except Exception as e:  # noqa: BLE001 — per-file isolation; continue to next file
                logger.error(f"Error loading Excel file {file_path}: {e}")
                continue

        # Step 2: Batch enrich all files if configured
        await self._apply_batch_enrichment(files_to_process)

        # Step 3: Chunk and yield documents
        for file_data in files_to_process:
            try:
                # Split content into enhanced chunks
                enhanced_chunks = await self.chunker.chunk_text_with_metadata(
                    file_data["content"],
                    file_data["path"],
                    file_data["metadata"],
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

            except Exception as e:  # noqa: BLE001 — per-file isolation; continue to next file
                logger.error(f"Error processing Excel file {file_data['path']}: {e}")
                continue
