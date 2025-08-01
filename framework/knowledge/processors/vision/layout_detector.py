"""
Layout Detector

This component parses vision analysis results to detect and extract structured
layout elements with bounding boxes, hierarchy, and content classification.
"""

import re
import logging
from typing import List, Dict, Any, Optional, Tuple

from ...base.document import LayoutElement, ContentType

logger = logging.getLogger(__name__)


class LayoutDetector:
    """
    Detects document layout elements from vision analysis results.
    
    This component analyzes the structured text output from vision models
    to identify headers, paragraphs, lists, tables, figures, and other
    layout elements, creating LayoutElement objects with appropriate metadata.
    """
    
    def __init__(self):
        """Initialize the layout detector."""
        # Layout element patterns for parsing vision results
        self.header_patterns = [
            r'^#{1,6}\s+(.+)$',  # Markdown headers
            r'^([A-Z][A-Z\s\d\.\-]+)$',  # All caps headers
            r'^(\d+\.?\s+[A-Z][^\.!?]*?)$',  # Numbered sections
        ]
        
        self.table_indicators = [
            r'\|.*\|',  # Pipe-separated tables
            r'Table\s+\d+',  # Table captions
        ]
        
        self.figure_indicators = [
            r'Figure\s+\d+',  # Figure captions
            r'Fig\.\s+\d+',  # Abbreviated figure captions
        ]
    
    async def detect_layout(self, 
                           image_data: Dict[str, Any], 
                           vision_content: Dict[str, Any]) -> List[LayoutElement]:
        """
        Detect layout elements from vision analysis results.
        
        Args:
            image_data: Original image data (for future coordinate extraction)
            vision_content: Vision analysis results
            
        Returns:
            List of LayoutElement objects representing document structure
        """
        try:
            text_content = vision_content.get("text", "")
            if not text_content:
                return []
            
            layout_elements = []
            lines = text_content.split('\n')
            
            for i, line in enumerate(lines):
                line = line.strip()
                if not line:
                    continue
                
                # Classify the line
                element_type = self._classify_line(line)
                
                # Create layout element
                element = self._create_layout_element(element_type, line, i)
                layout_elements.append(element)
            
            logger.info(f"Layout detection found {len(layout_elements)} elements")
            return layout_elements
            
        except Exception as e:
            logger.error(f"Layout detection failed: {e}")
            return []
    
    def _classify_line(self, line: str) -> ContentType:
        """Classify a line of text into a content type."""
        # Check for headers
        for pattern in self.header_patterns:
            if re.match(pattern, line, re.IGNORECASE):
                return ContentType.HEADER
        
        # Check for tables
        for pattern in self.table_indicators:
            if re.search(pattern, line):
                return ContentType.TABLE
        
        # Check for figures
        for pattern in self.figure_indicators:
            if re.search(pattern, line, re.IGNORECASE):
                return ContentType.FIGURE
        
        # Default to text
        return ContentType.TEXT
    
    def _create_layout_element(self, element_type: ContentType, text: str, line_number: int) -> LayoutElement:
        """Create a LayoutElement with estimated positioning."""
        # Estimate bounding box
        y_estimate = line_number * 20
        bbox = [0, y_estimate, len(text) * 8, y_estimate + 20]
        
        confidence = 0.8 if element_type != ContentType.TEXT else 0.7
        
        return LayoutElement(
            element_type=element_type,
            bbox=bbox,
            confidence=confidence,
            text=text,
            page_number=1,
            reading_order=line_number,
            custom_properties={
                "line_number": line_number,
                "estimated_coordinates": True
            }
        )
    
    def __str__(self) -> str:
        return "LayoutDetector(vision_based)"
