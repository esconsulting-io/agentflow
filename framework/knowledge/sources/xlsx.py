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
        chunking_config: ChunkingConfig | None = None,
        # Legacy parameters for backward compatibility
        chunk_size: int = 1200,  # Larger for tabular data
        chunk_overlap: int = 100,
        enable_llm_enrichment: bool = False,
        extra_metadata: dict | None = None,
        per_file_metadata: dict | None = None,
        # ML processing parameters
        enable_ml_processing: bool = True,  # Default enabled for Excel
        enable_layout_detection: bool = False,  # Not as relevant for spreadsheets
        enable_table_extraction: bool = True,  # Very important for Excel
        ml_confidence_threshold: float = 0.7,
        # Excel-specific parameters
        max_rows_per_sheet: int = 1000,  # Limit for very large spreadsheets
        include_empty_cells: bool = False,
        include_formulas: bool = True,
    ):
        self.paths = paths
        self.enable_llm_enrichment = enable_llm_enrichment
        self.extra_metadata = extra_metadata or {}
        self.per_file_metadata = per_file_metadata or {}

        # ML processing configuration
        self.enable_ml_processing = enable_ml_processing
        self.enable_layout_detection = enable_layout_detection
        self.enable_table_extraction = enable_table_extraction
        self.ml_confidence_threshold = ml_confidence_threshold

        # Excel-specific configuration
        self.max_rows_per_sheet = max_rows_per_sheet
        self.include_empty_cells = include_empty_cells
        self.include_formulas = include_formulas

        # Initialize ML processor
        self.ml_processor = None
        if self.enable_ml_processing:
            try:
                from ..processors.universal_ml_processor import UniversalMLProcessor

                self.ml_processor = UniversalMLProcessor()
                if self.ml_processor.is_available():
                    logger.info("✅ ML processing enabled for ExcelKnowledgeSource")
                else:
                    logger.warning("⚠️ ML processing requested but not available")
                    self.enable_ml_processing = False
            except ImportError as e:
                logger.warning(f"⚠️ Could not initialize ML processor: {e}")
                self.enable_ml_processing = False

        # Use provided config or create default with legacy parameters
        self.chunking_config = self._configure_chunking(
            chunking_config,
            chunk_size,
            chunk_overlap,
            "json",  # Structured data approach
        )

        # Create appropriate chunker
        self.chunker = DocumentSplitter.create_chunker(self.chunking_config)

    async def _read_excel(self, file_path: str) -> tuple[str, dict]:
        """
        Reads an Excel file and returns its content with metadata.

        Uses pandas for robust Excel reading with fallback options.
        """
        try:
            # Try to use pandas for Excel reading (most robust)
            try:
                import pandas as pd

                # Read all sheets
                all_sheets = pd.read_excel(
                    file_path, sheet_name=None, nrows=self.max_rows_per_sheet
                )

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
                    sheet_content.append(
                        f"Dimensions: {len(df)} rows × {len(df.columns)} columns"
                    )

                    if not df.empty:
                        # Add column headers
                        sheet_content.append(
                            f"Columns: {', '.join(map(str, df.columns))}"
                        )

                        # Add sample of data (first few rows)
                        sheet_content.append("\nData preview:")

                        # Convert to string representation, handling various data types
                        df_str = df.head(10).to_string(
                            index=True, na_rep="", max_cols=20
                        )
                        sheet_content.append(df_str)

                        # Add summary statistics for numeric columns
                        numeric_cols = df.select_dtypes(include=["number"]).columns
                        if len(numeric_cols) > 0:
                            sheet_content.append("\nNumeric column summaries:")
                            for col in numeric_cols[
                                :5
                            ]:  # Limit to first 5 numeric columns
                                series = df[col].dropna()
                                if len(series) > 0:
                                    sheet_content.append(
                                        f"  {col}: min={series.min():.2f}, max={series.max():.2f}, mean={series.mean():.2f}"
                                    )

                    content_parts.append("\n".join(sheet_content))
                    metadata["sheets"].append(sheet_metadata)

                content = "\n\n".join(content_parts)
                logger.debug(
                    f"Extracted content from Excel: {len(content)} chars, {len(all_sheets)} sheets"
                )

                return content, metadata

            except ImportError:
                logger.warning("pandas not available for Excel reading, using fallback")
                # Fallback to basic file info
                return f"Excel file: {os.path.basename(file_path)}", {"sheet_count": 0}

        except Exception as e:
            logger.error(f"Error reading Excel file {file_path}: {e}")
            return "", {}

    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Load and process Excel files with ML-enhanced table extraction.
        """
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
                try:
                    base = Path(file_path).name
                    per_file = self.per_file_metadata.get(base, {})
                    if self.extra_metadata:
                        chunking_metadata.update(self.extra_metadata)
                    if per_file:
                        chunking_metadata.update(per_file)
                except Exception:
                    pass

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
                        if ml_results.get("tables") or ml_results.get(
                            "layout_elements"
                        ):
                            enhanced_content, ml_metadata = (
                                await self.ml_processor.enhance_document_content(
                                    content, file_path, ml_results
                                )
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

                # Split content into enhanced chunks
                enhanced_chunks = await self.chunker.chunk_text_with_metadata(
                    content,
                    file_path,
                    chunking_metadata,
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
                                    if hasattr(
                                        enhanced_doc.quality_metrics, "model_dump"
                                    )
                                    else enhanced_doc.quality_metrics.dict()
                                )
                                if enhanced_doc.quality_metrics
                                else None
                            ),
                            "chunking_strategy": self.chunking_config.strategy.value,
                            "token_count": (
                                enhanced_doc.quality_metrics.token_count
                                if enhanced_doc.quality_metrics
                                else None
                            ),
                            "character_count": (
                                enhanced_doc.quality_metrics.character_count
                                if enhanced_doc.quality_metrics
                                else None
                            ),
                            # ML processing results
                            "ml_processing_applied": self.enable_ml_processing,
                            "ml_tables_extracted": (
                                len(ml_results.get("tables", [])) if ml_results else 0
                            ),
                            "ml_elements_extracted": (
                                len(ml_results.get("layout_elements", []))
                                if ml_results
                                else 0
                            ),
                        },
                    )

                logger.info(
                    f"Successfully processed Excel {file_path} into {len(enhanced_chunks)} chunks using {self.chunking_config.strategy.value} strategy"
                )

            except Exception as e:
                logger.error(f"Error processing Excel file {file_path}: {e}")
                continue
