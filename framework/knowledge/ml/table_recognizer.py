"""
ML Table Recognizer - Lightweight table extraction using unstructured and pdfplumber
"""

import logging
from typing import List, Dict, Any, Optional, Union
from pathlib import Path
import pandas as pd

logger = logging.getLogger(__name__)

class MLTableExtractor:
    """Lightweight table extraction using unstructured and pdfplumber libraries."""
    
    def __init__(self, model_manager=None):
        """Initialize lightweight table extractor."""
        self.model_manager = model_manager
        self.labels = [
            "table", "table column", "table row", "table column header",
            "table projected row header", "table spanning cell"
        ]
        
        # Check library availability
        self.unstructured_available = False
        self.pdfplumber_available = False
        
        try:
            import unstructured
            from unstructured.partition.pdf import partition_pdf
            from unstructured.partition.auto import partition
            self.unstructured_available = True
            self.partition_pdf = partition_pdf
            self.partition = partition
            logger.debug("✅ unstructured library available for table extraction")
        except ImportError as e:
            logger.debug(f"unstructured library not available: {e}")
        
        try:
            import pdfplumber
            self.pdfplumber_available = True
            self.pdfplumber = pdfplumber
            logger.debug("✅ pdfplumber library available for enhanced table extraction")
        except ImportError as e:
            logger.debug(f"pdfplumber library not available: {e}")
        
        if self.is_available():
            logger.info("✅ MLTableExtractor initialized with lightweight libraries")
        else:
            logger.warning("⚠️ No table extraction libraries available")
    
    def is_available(self):
        """Check if table extraction is available."""
        return self.unstructured_available or self.pdfplumber_available
    
    async def extract_tables_ml(self, file_paths: Union[List[str], List[Path]], threshold=0.5):
        """
        Extract table structures using lightweight libraries.
        
        Args:
            file_paths: List of file paths to process
            threshold: Confidence threshold (not used, kept for compatibility)
            
        Returns:
            List of extracted tables for each file
        """
        if not self.is_available():
            logger.warning("Table extraction not available - returning empty results")
            return [[] for _ in file_paths]
        
        results = []
        
        for file_path in file_paths:
            try:
                file_path = Path(file_path)
                logger.debug(f"Processing table extraction for: {file_path}")
                
                tables = []
                
                if file_path.suffix.lower() == '.pdf':
                    # For PDFs, use both methods for best results
                    tables.extend(await self._extract_tables_from_pdf(file_path))
                else:
                    # For other formats, use unstructured
                    tables.extend(await self._extract_tables_with_unstructured(file_path))
                
                results.append(tables)
                logger.debug(f"Extracted {len(tables)} tables from {file_path}")
                
            except Exception as e:
                logger.error(f"Error extracting tables from {file_path}: {e}")
                results.append([])
        
        return results
    
    async def _extract_tables_from_pdf(self, file_path: Path) -> List[Dict[str, Any]]:
        """Extract tables from PDF using both unstructured and pdfplumber."""
        tables = []
        
        # Method 1: Try pdfplumber first (often better for table structure)
        if self.pdfplumber_available:
            try:
                pdfplumber_tables = await self._extract_with_pdfplumber(file_path)
                tables.extend(pdfplumber_tables)
                logger.debug(f"pdfplumber found {len(pdfplumber_tables)} tables")
            except Exception as e:
                logger.debug(f"pdfplumber extraction failed: {e}")
        
        # Method 2: Use unstructured as fallback/supplement
        if self.unstructured_available:
            try:
                unstructured_tables = await self._extract_with_unstructured_pdf(file_path)
                # Only add if we didn't get good results from pdfplumber
                if not tables or len(unstructured_tables) > len(tables):
                    tables.extend(unstructured_tables)
                logger.debug(f"unstructured found {len(unstructured_tables)} tables")
            except Exception as e:
                logger.debug(f"unstructured extraction failed: {e}")
        
        return tables
    
    async def _extract_with_pdfplumber(self, file_path: Path) -> List[Dict[str, Any]]:
        """Extract tables using pdfplumber (usually better for table structure)."""
        tables = []
        
        with self.pdfplumber.open(str(file_path)) as pdf:
            for page_num, page in enumerate(pdf.pages):
                page_tables = page.extract_tables()
                
                for table_idx, table_data in enumerate(page_tables):
                    if table_data and len(table_data) > 1:  # Skip empty or single-row tables
                        # Convert to structured format
                        structured_table = self._structure_table_data(
                            table_data, page_num, table_idx, "pdfplumber"
                        )
                        if structured_table:
                            tables.append(structured_table)
        
        return tables
    
    async def _extract_with_unstructured_pdf(self, file_path: Path) -> List[Dict[str, Any]]:
        """Extract tables using unstructured library."""
        tables = []
        
        try:
            # Partition with table structure inference
            elements = self.partition_pdf(
                filename=str(file_path),
                strategy="fast",
                infer_table_structure=True,
                include_page_breaks=True
            )
            
            for idx, element in enumerate(elements):
                if str(type(element).__name__) == 'Table':
                    # Extract table data
                    table_data = self._extract_table_from_unstructured_element(element, idx)
                    if table_data:
                        tables.append(table_data)
        
        except Exception as e:
            logger.debug(f"Unstructured PDF table extraction failed: {e}")
        
        return tables
    
    async def _extract_tables_with_unstructured(self, file_path: Path) -> List[Dict[str, Any]]:
        """Extract tables from non-PDF files using unstructured."""
        tables = []
        
        if not self.unstructured_available:
            return tables
        
        try:
            elements = self.partition(
                filename=str(file_path),
                strategy="fast"
            )
            
            for idx, element in enumerate(elements):
                if str(type(element).__name__) == 'Table':
                    table_data = self._extract_table_from_unstructured_element(element, idx)
                    if table_data:
                        tables.append(table_data)
        
        except Exception as e:
            logger.debug(f"Unstructured table extraction failed: {e}")
        
        return tables
    
    def _structure_table_data(self, raw_data: List[List[str]], page_num: int, 
                            table_idx: int, source: str) -> Optional[Dict[str, Any]]:
        """Structure raw table data into our standard format."""
        try:
            if not raw_data or len(raw_data) < 2:
                return None
            
            # Clean and filter empty rows/columns
            cleaned_data = []
            for row in raw_data:
                if row and any(cell and str(cell).strip() for cell in row):
                    cleaned_row = [str(cell).strip() if cell else "" for cell in row]
                    cleaned_data.append(cleaned_row)
            
            if len(cleaned_data) < 2:
                return None
            
            # Assume first row is header
            headers = cleaned_data[0]
            data_rows = cleaned_data[1:]
            
            # Create DataFrame for easy manipulation
            try:
                df = pd.DataFrame(data_rows, columns=headers)
                
                return {
                    'type': 'table',
                    'source': source,
                    'page': page_num,
                    'table_index': table_idx,
                    'headers': headers,
                    'data': data_rows,
                    'dataframe': df.to_dict('records'),  # List of row dicts
                    'shape': [len(data_rows), len(headers)],
                    'confidence': 0.9,  # High confidence for structured extraction
                    'metadata': {
                        'extraction_method': source,
                        'page_number': page_num,
                        'table_id': f"table_{page_num}_{table_idx}"
                    }
                }
            except Exception as e:
                logger.debug(f"Error creating DataFrame: {e}")
                # Fallback without DataFrame
                return {
                    'type': 'table',
                    'source': source,
                    'page': page_num,
                    'table_index': table_idx,
                    'headers': headers,
                    'data': data_rows,
                    'shape': [len(data_rows), len(headers)],
                    'confidence': 0.8,
                    'metadata': {
                        'extraction_method': source,
                        'page_number': page_num,
                        'table_id': f"table_{page_num}_{table_idx}"
                    }
                }
        
        except Exception as e:
            logger.warning(f"Error structuring table data: {e}")
            return None
    
    def _extract_table_from_unstructured_element(self, element, idx: int) -> Optional[Dict[str, Any]]:
        """Extract table data from an unstructured Table element."""
        try:
            # Get table text
            table_text = str(element)
            
            # Try to parse as CSV-like structure
            lines = table_text.strip().split('\n')
            if len(lines) < 2:
                return None
            
            # Simple parsing - assuming tab or multiple space separation
            table_data = []
            for line in lines:
                # Try multiple delimiters
                if '\t' in line:
                    row = [cell.strip() for cell in line.split('\t')]
                elif '|' in line:
                    row = [cell.strip() for cell in line.split('|') if cell.strip()]
                else:
                    # Split on multiple spaces
                    row = [cell for cell in line.split() if cell]
                
                if row:
                    table_data.append(row)
            
            if len(table_data) >= 2:
                # Get page number from metadata if available
                page_num = getattr(element, 'metadata', {}).get('page_number', 0)
                
                return self._structure_table_data(table_data, page_num, idx, "unstructured")
        
        except Exception as e:
            logger.debug(f"Error extracting unstructured table element: {e}")
        
        return None
