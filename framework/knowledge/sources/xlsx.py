"""
Excel Knowledge Source

Specialized knowledge source for Excel spreadsheets (.xlsx, .xls)
with ML-powered table extraction and data analysis.
"""

import logging
import os
from collections.abc import AsyncGenerator
from pathlib import Path

from framework.knowledge.base import BaseKnowledgeSource, Document
from framework.knowledge.chunking import ChunkingConfig, DocumentSplitter

logger = logging.getLogger(__name__)


class ExcelKnowledgeSource(BaseKnowledgeSource):
    """
    Knowledge source for Excel files with ML-enhanced table processing.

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
        enable_llm_enrichment: bool = False,
        enrichment_schema=None,
        kb_metadata: dict | None = None,
    ):
        self.paths = paths
        self.enable_llm_enrichment = enable_llm_enrichment
        self.enrichment_schema = enrichment_schema
        self.kb_metadata = kb_metadata or {}
        self.chunking_config = chunking_config
        self.chunker = DocumentSplitter.create_chunker(chunking_config)

    async def _read_excel(self, file_path: str) -> tuple[str, dict]:
        """
        Reads an Excel file and returns its content with metadata.

        Requires pandas - will fail if not installed.
        """
        import pandas as pd

        # Read all sheets
        all_sheets = pd.read_excel(file_path, sheet_name=None, nrows=self.max_rows_per_sheet)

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

                # Add sample of data (first few rows)
                sheet_content.append("\nData preview:")

                # Convert to string representation, handling various data types
                df_str = df.head(10).to_string(index=True, na_rep="", max_cols=20)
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

    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Load and process Excel files with ML-enhanced table extraction and batch enrichment.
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
                    "file_name": os.path.basename(file_path),
                    "file_size": file_size,
                    "file_extension": file_ext,
                    **excel_metadata,  # Include Excel-specific metadata
                }

                # Merge user-supplied metadata
                base = Path(file_path).name
                if self.kb_metadata:
                    chunking_metadata.update(self.kb_metadata)

                # Apply ML processing if enabled (especially table extraction)
                ml_results = {}
                if self.enable_ml_processing and self.ml_processor:
                    try:
                        ml_results = await self.ml_processor.process_document(
                            file_path,
                            enable_layout_detection=self.enable_layout_detection,
                            enable_table_extraction=self.enable_table_extraction,
                            confidence_threshold=self.ml_confidence_threshold,
                        )

                        # Enhance content with ML results
                        if ml_results.get("tables") or ml_results.get("layout_elements"):
                            enhanced_content, ml_metadata = await self.ml_processor.enhance_document_content(
                                content, file_path, ml_results
                            )
                            content = enhanced_content
                            chunking_metadata.update(ml_metadata)
                            logger.debug(
                                f"ML processing enhanced {file_path}: "
                                f"{len(ml_results.get('tables', []))} tables, "
                                f"{len(ml_results.get('layout_elements', []))} elements"
                            )
                    except Exception as e:
                        logger.warning(f"ML processing failed for {file_path}: {e}")

                files_to_process.append({
                    "path": file_path,
                    "content": content,
                    "metadata": chunking_metadata,
                    "ml_results": ml_results,  # Store ML results for later reference
                })

            except Exception as e:
                logger.error(f"Error loading Excel file {file_path}: {e}")
                continue

        # Step 2: Batch enrich all files if configured
        if self.enrichment_schema and files_to_process:
            try:
                from framework.knowledge.enrichment import EnrichmentProcessor
                
                processor = EnrichmentProcessor(self.enrichment_schema)
                
                # Prepare batch items: (content, context) tuples
                batch_items = [
                    (
                        file_data["content"],
                        {"filename": file_data["path"], "file_size": file_data["metadata"]["file_size"]}
                    )
                    for file_data in files_to_process
                ]
                
                # Batch enrich in parallel
                enrichment_results = await processor.enrich_batch(batch_items)
                
                # Apply enrichment results to metadata
                for file_data, result in zip(files_to_process, enrichment_results):
                    if result["success"]:
                        file_data["metadata"].update(result["metadata"])
                    else:
                        logger.warning(f"Enrichment failed for {file_data['path']}: {result.get('warnings', [])}")
                        
            except Exception as e:
                logger.warning(f"Batch enrichment failed, skipping: {e}")

        # Step 3: Chunk and yield documents
        for file_data in files_to_process:
            try:
                # Split content into enhanced chunks
                enhanced_chunks = await self.chunker.chunk_text_with_metadata(
                    file_data["content"],
                    file_data["path"],
                    file_data["metadata"],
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
                                (
                                    enhanced_doc.quality_metrics.model_dump()
                                    if hasattr(enhanced_doc.quality_metrics, "model_dump")
                                    else enhanced_doc.quality_metrics.dict()
                                )
                                if enhanced_doc.quality_metrics
                                else None
                            ),
                            "chunking_strategy": self.chunking_config.strategy.value,
                            "token_count": (
                                enhanced_doc.quality_metrics.token_count if enhanced_doc.quality_metrics else None
                            ),
                            "character_count": (
                                enhanced_doc.quality_metrics.character_count if enhanced_doc.quality_metrics else None
                            ),
                            # ML processing results
                            "ml_processing_applied": self.enable_ml_processing,
                            "ml_tables_extracted": (len(file_data["ml_results"].get("tables", [])) if file_data["ml_results"] else 0),
                            "ml_elements_extracted": (len(file_data["ml_results"].get("layout_elements", [])) if file_data["ml_results"] else 0),
                        },
                    )

            except Exception as e:
                logger.error(f"Error processing Excel file {file_data['path']}: {e}")
                continue
