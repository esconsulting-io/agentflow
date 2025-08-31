"""
ML Layout Recognizer - Lightweight document element detection using unstructured library
"""

import logging
from typing import List, Dict, Any, Optional, Union
from pathlib import Path
import tempfile
import os

logger = logging.getLogger(__name__)

class MLLayoutDetector:
    """Lightweight document layout detection using the unstructured library."""
    
    def __init__(self, model_manager=None):
        """Initialize lightweight layout detector."""
        self.model_manager = model_manager
        self.labels = [
            "_background_", "Text", "Title", "Figure", "Figure caption", 
            "Table", "Table caption", "Header", "Footer", "Reference", "Equation"
        ]
        
        # Check if unstructured is available
        try:
            import unstructured
            from unstructured.partition.pdf import partition_pdf
            from unstructured.partition.auto import partition
            self.unstructured_available = True
            self.partition_pdf = partition_pdf
            self.partition = partition
            logger.info("✅ MLLayoutDetector initialized with unstructured library")
        except ImportError as e:
            self.unstructured_available = False
            logger.warning(f"⚠️ unstructured library not available: {e}")
    
    def is_available(self):
        """Check if layout detection is available."""
        return self.unstructured_available
    
    async def detect_layout_ml(self, file_paths: Union[List[str], List[Path]], threshold=0.5):
        """
        Detect layout elements using the unstructured library.
        
        Args:
            file_paths: List of file paths to process
            threshold: Confidence threshold (not used with unstructured, kept for compatibility)
            
        Returns:
            List of detected layout elements for each file
        """
        if not self.is_available():
            logger.warning("Layout detection not available - returning empty results")
            return [[] for _ in file_paths]
        
        results = []
        
        for file_path in file_paths:
            try:
                file_path = Path(file_path)
                logger.debug(f"Processing layout detection for: {file_path}")
                
                # Use unstructured to partition the document
                if file_path.suffix.lower() == '.pdf':
                    # For PDFs, use PDF-specific partitioning
                    elements = self.partition_pdf(
                        filename=str(file_path),
                        strategy="fast",  # Use fast strategy to avoid heavy models
                        infer_table_structure=True,
                        extract_images_in_pdf=False,  # Keep it lightweight
                        extract_image_block_types=["Image", "Table"]
                    )
                else:
                    # For other formats, use auto-detection
                    elements = self.partition(
                        filename=str(file_path),
                        strategy="fast"
                    )
                
                # Convert unstructured elements to our format
                layout_elements = []
                for element in elements:
                    layout_element = self._convert_unstructured_element(element)
                    if layout_element:
                        layout_elements.append(layout_element)
                
                results.append(layout_elements)
                logger.debug(f"Extracted {len(layout_elements)} layout elements from {file_path}")
                
            except Exception as e:
                logger.error(f"Error processing layout for {file_path}: {e}")
                results.append([])
        
        return results
    
    def _convert_unstructured_element(self, element) -> Optional[Dict[str, Any]]:
        """Convert unstructured element to our layout element format."""
        try:
            # Map unstructured element types to our labels
            element_type = str(type(element).__name__)
            
            type_mapping = {
                'Title': 'Title',
                'NarrativeText': 'Text', 
                'Text': 'Text',
                'ListItem': 'Text',
                'Table': 'Table',
                'Image': 'Figure',
                'Header': 'Header',
                'Footer': 'Footer',
                'FigureCaption': 'Figure caption',
                'TableCaption': 'Table caption',
                'Formula': 'Equation',
                'EmailAddress': 'Text',
                'Address': 'Text',
                'PageBreak': '_background_'
            }
            
            mapped_type = type_mapping.get(element_type, 'Text')
            
            # Extract coordinates if available - handle different metadata types
            element_metadata = getattr(element, 'metadata', {})
            bbox = None
            coordinates = None
            
            # Handle different metadata object types from unstructured
            if element_metadata:
                try:
                    # Try dictionary-style access first
                    if hasattr(element_metadata, 'get'):
                        coordinates = element_metadata.get('coordinates', {})
                    elif hasattr(element_metadata, '__dict__'):
                        # Try object attribute access
                        coordinates = getattr(element_metadata, 'coordinates', {})
                    elif hasattr(element_metadata, 'coordinates'):
                        coordinates = element_metadata.coordinates
                except Exception:
                    pass
            
            if coordinates and hasattr(coordinates, 'points'):
                try:
                    points = coordinates.points
                    if points and len(points) >= 4:
                        # Convert points to bounding box [x0, y0, x1, y1]
                        xs = [p[0] for p in points]
                        ys = [p[1] for p in points]
                        bbox = [min(xs), min(ys), max(xs), max(ys)]
                except Exception:
                    pass
            
            layout_element = {
                'type': mapped_type,
                'text': str(element),
                'confidence': 0.9,  # unstructured doesn't provide confidence, use high default
                'bbox': bbox,
                'metadata': element_metadata if hasattr(element_metadata, '__dict__') else {}
            }
            
            # Add coordinates for compatibility
            if bbox:
                layout_element.update({
                    'x0': bbox[0], 'y0': bbox[1],
                    'x1': bbox[2], 'y1': bbox[3],
                    'top': bbox[1], 'bottom': bbox[3],
                    'left': bbox[0], 'right': bbox[2]
                })
            
            return layout_element
            
        except Exception as e:
            logger.warning(f"Error converting element {element}: {e}")
            return None
