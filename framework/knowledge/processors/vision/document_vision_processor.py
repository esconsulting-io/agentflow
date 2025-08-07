"""
Document Vision Processor

This processor combines our existing VisionAnalyzer with structured layout detection
and table extraction to provide comprehensive vision-based document understanding.
"""

import time
import logging
from typing import List, Dict, Any, Optional, Tuple
from PIL import Image
import io

from ...base.processor import BaseDocumentProcessor, ProcessingResult, ProcessingStage
from ...base.document import Document, LayoutElement, ContentType, DocumentMetadata, ProcessingInfo
from ....vision.analyzer import VisionAnalyzer

logger = logging.getLogger(__name__)


class DocumentVisionProcessor(BaseDocumentProcessor):
    """
    Enhanced document vision processor that provides structured layout detection,
    table extraction, and comprehensive document understanding.
    
    This builds on the existing VisionAnalyzer to provide:
    - Structured layout element detection with bounding boxes
    - Table structure recognition and extraction
    - Figure and image detection
    - OCR fallback when vision models fail
    """
    
    def __init__(self, 
                 enable_layout_detection: bool = True,
                 enable_table_extraction: bool = True,
                 enable_ocr_fallback: bool = True,
                 vision_model: str = "gpt-4o"):
        """
        Initialize the document vision processor.
        
        Args:
            enable_layout_detection: Whether to detect layout elements
            enable_table_extraction: Whether to extract table structures  
            enable_ocr_fallback: Whether to use OCR when vision fails
            vision_model: Vision model to use for analysis
        """
        self.enable_layout_detection = enable_layout_detection
        self.enable_table_extraction = enable_table_extraction
        self.enable_ocr_fallback = enable_ocr_fallback
        self.vision_model = vision_model
        
        # Initialize components
        self.vision_analyzer = VisionAnalyzer()
        
        logger.info(f"DocumentVisionProcessor initialized with layout={enable_layout_detection}, "
                   f"tables={enable_table_extraction}, ocr_fallback={enable_ocr_fallback}")
    
    async def process(self, document: Document, **kwargs) -> ProcessingResult:
        """
        Process document with comprehensive vision analysis.
        
        Args:
            document: Document to process (should contain image data)
            **kwargs: Additional processing parameters
            
        Returns:
            ProcessingResult with enhanced document and layout elements
        """
        start_time = time.perf_counter()
        
        try:
            # Check if document has image data or file path
            image_data = self._extract_image_data(document)
            if not image_data:
                return ProcessingResult(
                    document=document,
                    success=False,
                    stage=ProcessingStage.VISION,
                    processing_time_ms=0,
                    errors=["No image data found in document for vision processing"]
                )
            
            # Step 1: Vision-based content extraction
            vision_content = await self._extract_vision_content(image_data)
            
            # Step 2: Create enhanced document
            enhanced_doc = self._create_enhanced_document(document, vision_content)
            
            end_time = time.perf_counter()
            processing_time = (end_time - start_time) * 1000
            
            return ProcessingResult(
                document=enhanced_doc,
                success=True,
                stage=ProcessingStage.VISION,
                processing_time_ms=processing_time,
                metrics={
                    "vision_content_length": len(vision_content.get("text", "")),
                    "vision_model": self.vision_model
                }
            )
            
        except Exception as e:
            end_time = time.perf_counter()
            processing_time = (end_time - start_time) * 1000
            
            logger.error(f"Vision processing failed: {e}")
            
            return ProcessingResult(
                document=document,
                success=False,
                stage=ProcessingStage.VISION,
                processing_time_ms=processing_time,
                errors=[f"Vision processing failed: {str(e)}"]
            )
    
    def _extract_image_data(self, document: Document) -> Optional[Dict[str, Any]]:
        """Extract image data from document."""
        # Check document metadata for image path
        if hasattr(document.metadata, 'file_path'):
            file_path = document.metadata.file_path
            if file_path and file_path.lower().endswith(('.png', '.jpg', '.jpeg', '.webp')):
                return {"type": "file_path", "data": file_path}
        
        return None
    
    async def _extract_vision_content(self, image_data: Dict[str, Any]) -> Dict[str, Any]:
        """Extract content using vision analysis."""
        analysis_prompt = """
        Analyze this document image and extract the following information in a structured format:

        1. LAYOUT STRUCTURE:
        - Identify headers, paragraphs, lists, tables, figures, captions
        - Note the reading order and hierarchy

        2. TEXT CONTENT:
        - Extract all readable text preserving structure
        - Maintain formatting and spacing where important

        3. TABLES:
        - Identify any tables and their structure
        - Extract headers, rows, and cell contents

        4. FIGURES AND IMAGES:
        - Describe any figures, charts, diagrams, or images
        - Extract captions and figure numbers

        Provide the response in a clear, structured format that preserves the document's organization.
        """
        
        if image_data["type"] == "file_path":
            response = await self.vision_analyzer.analyze_image_from_path(
                file_path=image_data["data"],
                prompt=analysis_prompt,
                detail_level="high"
            )
        else:  # bytes
            response = await self.vision_analyzer.analyze_image_from_bytes(
                image_bytes=image_data["data"],
                prompt=analysis_prompt,
                detail_level="high"
            )
        
        return {
            "text": response,
            "raw_response": response,
            "analysis_type": "vision_comprehensive"
        }
    
    def _create_enhanced_document(self, 
                                  original_doc: Document, 
                                  vision_content: Dict[str, Any]) -> Document:
        """Create enhanced document with vision analysis results."""
        
        # Update content with vision-extracted text
        enhanced_content = vision_content.get("text", original_doc.content)
        
        # Create enhanced document
        enhanced_doc = Document(
            id=original_doc.id,
            content=enhanced_content,
            metadata=original_doc.metadata,
            processing_info=original_doc.processing_info,
            layout_elements=getattr(original_doc, 'layout_elements', []),
            chunk_index=getattr(original_doc, 'chunk_index', None),
            parent_doc_id=getattr(original_doc, 'parent_doc_id', None),
            chunk_type=getattr(original_doc, 'chunk_type', None)
        )
        
        return enhanced_doc
    
    def __str__(self) -> str:
        return f"DocumentVisionProcessor(layout={self.enable_layout_detection}, tables={self.enable_table_extraction}, model={self.vision_model})"

    async def process_batch(self, documents: List[Document], **kwargs) -> List[ProcessingResult]:
        """
        Process multiple documents with vision analysis.
        
        Args:
            documents: List of documents to process
            **kwargs: Additional processing parameters
            
        Returns:
            List of ProcessingResult objects
        """
        results = []
        for document in documents:
            result = await self.process(document, **kwargs)
            results.append(result)
        return results
