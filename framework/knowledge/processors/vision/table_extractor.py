"""
Table Extractor

This component extracts and structures table data from vision analysis results,
creating LayoutElement objects with table-specific metadata and structured data.
"""

import re
import logging
from typing import List, Dict, Any, Optional, Tuple

from ...base.document import LayoutElement, ContentType

logger = logging.getLogger(__name__)


class TableExtractor:
    """
    Extracts structured table data from vision analysis results.
    
    This component identifies tables in vision analysis output and converts
    them into structured LayoutElement objects with table-specific metadata,
    including headers, rows, columns, and cell data.
    """
    
    def __init__(self):
        """Initialize the table extractor."""
        # Table detection patterns
        self.table_patterns = [
            r'Table\s+\d+',  # Table captions
            r'^\s*\|.*\|.*\|',  # Pipe-separated tables
            r'^\s*[-\+\|]+\s*$',  # Table borders
        ]
    
    async def extract_tables(self, 
                            image_data: Dict[str, Any], 
                            vision_content: Dict[str, Any]) -> List[LayoutElement]:
        """
        Extract table structures from vision analysis results.
        
        Args:
            image_data: Original image data
            vision_content: Vision analysis results
            
        Returns:
            List of LayoutElement objects representing tables
        """
        try:
            text_content = vision_content.get("text", "")
            if not text_content:
                return []
            
            tables = []
            lines = text_content.split('\n')
            
            # Find table regions
            table_regions = self._identify_table_regions(lines)
            
            for region_start, region_end in table_regions:
                table_lines = lines[region_start:region_end + 1]
                table_element = self._parse_table_region(table_lines, region_start)
                
                if table_element:
                    tables.append(table_element)
            
            logger.info(f"Table extraction found {len(tables)} tables")
            return tables
            
        except Exception as e:
            logger.error(f"Table extraction failed: {e}")
            return []
    
    def _identify_table_regions(self, lines: List[str]) -> List[Tuple[int, int]]:
        """Identify regions in the text that contain tables."""
        regions = []
        current_region_start = None
        
        for i, line in enumerate(lines):
            line_stripped = line.strip()
            
            # Check if this line indicates a table
            is_table_line = self._is_table_line(line_stripped)
            
            if is_table_line:
                if current_region_start is None:
                    current_region_start = i
            else:
                if current_region_start is not None:
                    regions.append((current_region_start, i - 1))
                    current_region_start = None
        
        # Handle case where table goes to end of document
        if current_region_start is not None:
            regions.append((current_region_start, len(lines) - 1))
        
        # Filter out regions that are too small to be meaningful tables
        regions = [(start, end) for start, end in regions if end - start >= 1]
        
        return regions
    
    def _is_table_line(self, line: str) -> bool:
        """Check if a line appears to be part of a table."""
        if not line:
            return False
        
        # Check for pipe-separated content
        if '|' in line and line.count('|') >= 2:
            return True
        
        # Check for table captions
        if re.search(r'Table\s+\d+', line, re.IGNORECASE):
            return True
        
        return False
    
    def _parse_table_region(self, lines: List[str], start_line: int) -> Optional[LayoutElement]:
        """Parse a table region into a structured LayoutElement."""
        try:
            # Clean and filter lines
            clean_lines = [line.strip() for line in lines if line.strip()]
            if not clean_lines:
                return None
            
            # Create table element
            table_text = '\n'.join(clean_lines)
            
            # Estimate table position
            y_estimate = start_line * 20
            table_bbox = [0, y_estimate, 500, y_estimate + len(clean_lines) * 20]
            
            return LayoutElement(
                element_type=ContentType.TABLE,
                bbox=table_bbox,
                confidence=0.8,
                text=table_text,
                page_number=1,
                reading_order=start_line,
                custom_properties={
                    "num_lines": len(clean_lines),
                    "extraction_method": "vision_analysis"
                }
            )
            
        except Exception as e:
            logger.error(f"Failed to parse table region: {e}")
            return None
    
    def __str__(self) -> str:
        return "TableExtractor(vision_based)"
