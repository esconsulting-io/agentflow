"""
Base Content Extractor Interface for Multi-Modal Content

This module provides the foundational interfaces for extracting different
types of content from documents, including text, images, tables, and
other structured elements.
"""

from abc import ABC, abstractmethod
from typing import List, Dict, Any, Optional, Union, Tuple
from pydantic import BaseModel, Field, ConfigDict
from enum import Enum
import logging

from .document import Document, LayoutElement, ContentType


class ExtractionQuality(Enum):
    """Quality levels for extracted content."""
    HIGH = "high"           # High confidence, clean extraction
    MEDIUM = "medium"       # Good extraction with minor issues
    LOW = "low"            # Extracted but with significant issues
    FAILED = "failed"      # Extraction failed


class ContentElement(BaseModel):
    """
    Represents an extracted content element with quality metrics.
    """
    element_id: str = Field(description="Unique identifier for the element")
    element_type: ContentType = Field(description="Type of extracted content")
    
    # Content data
    text_content: Optional[str] = Field(None, description="Extracted text content")
    structured_data: Optional[Dict[str, Any]] = Field(None, description="Structured representation")
    binary_data: Optional[bytes] = Field(None, description="Binary data for images/files")
    
    # Quality and confidence
    quality: ExtractionQuality = Field(default=ExtractionQuality.LOW, description="Quality assessment of extraction")
    confidence_score: float = Field(ge=0.0, le=1.0, description="Confidence in extraction quality")
    
    # Metadata
    source_bbox: Optional[List[float]] = Field(None, description="Source bounding box")
    page_number: Optional[int] = Field(None, description="Source page number")
    processing_notes: List[str] = Field(default_factory=list, description="Processing notes and warnings")
    
    model_config = ConfigDict(arbitrary_types_allowed=True)


class ExtractionResult(BaseModel):
    """
    Result of content extraction with metrics and quality information.
    """
    elements: List[ContentElement] = Field(description="Extracted content elements")
    
    # Extraction metrics
    total_elements_found: int = Field(description="Total elements detected")
    successful_extractions: int = Field(description="Number of successful extractions")
    failed_extractions: int = Field(description="Number of failed extractions")
    
    # Quality metrics
    avg_confidence: float = Field(ge=0.0, le=1.0, description="Average confidence score")
    quality_distribution: Dict[str, int] = Field(default_factory=dict, description="Count by quality level")
    
    # Processing information
    processing_time_ms: float = Field(description="Time taken for extraction")
    models_used: List[str] = Field(default_factory=list, description="Models/methods used")
    
    # Warnings and errors
    warnings: List[str] = Field(default_factory=list, description="Extraction warnings")
    errors: List[str] = Field(default_factory=list, description="Extraction errors")


class BaseContentExtractor(ABC):
    """
    Base interface for content extractors.
    
    This interface defines the contract for extracting specific types of content
    from documents, such as tables, images, or structured text.
    """
    
    def __init__(self, 
                 extractor_name: str,
                 supported_types: List[ContentType],
                 min_confidence_threshold: float = 0.5):
        self.extractor_name = extractor_name
        self.supported_types = supported_types
        self.min_confidence_threshold = min_confidence_threshold
        self.logger = logging.getLogger(f"{__name__}.{extractor_name}")
    
    @abstractmethod
    async def extract(self, 
                     document: Document,
                     target_types: Optional[List[ContentType]] = None,
                     **kwargs) -> ExtractionResult:
        """
        Extract content elements from a document.
        
        Args:
            document: Document to extract content from
            target_types: Specific content types to extract (None for all supported)
            **kwargs: Additional extraction parameters
            
        Returns:
            ExtractionResult with extracted elements and metrics
        """
        pass
    
    def can_extract(self, content_type: ContentType) -> bool:
        """
        Check if this extractor can handle the given content type.
        
        Args:
            content_type: Type of content to extract
            
        Returns:
            True if this extractor supports the content type
        """
        return content_type in self.supported_types
    
    def get_extraction_parameters(self) -> Dict[str, Any]:
        """
        Get available extraction parameters and their descriptions.
        
        Returns:
            Dictionary of parameter names and descriptions
        """
        return {
            "min_confidence": "Minimum confidence threshold for extraction",
            "max_elements": "Maximum number of elements to extract",
            "quality_filter": "Filter by minimum quality level"
        }
    
    def filter_by_confidence(self, 
                           elements: List[ContentElement],
                           min_confidence: Optional[float] = None) -> List[ContentElement]:
        """
        Filter extracted elements by confidence threshold.
        
        Args:
            elements: List of extracted elements
            min_confidence: Minimum confidence threshold (uses instance default if None)
            
        Returns:
            Filtered list of elements
        """
        threshold = min_confidence or self.min_confidence_threshold
        return [elem for elem in elements if elem.confidence_score >= threshold]
    
    def filter_by_quality(self, 
                         elements: List[ContentElement],
                         min_quality: ExtractionQuality = ExtractionQuality.MEDIUM) -> List[ContentElement]:
        """
        Filter extracted elements by quality level.
        
        Args:
            elements: List of extracted elements
            min_quality: Minimum quality level
            
        Returns:
            Filtered list of elements
        """
        quality_order = {
            ExtractionQuality.FAILED: 0,
            ExtractionQuality.LOW: 1,
            ExtractionQuality.MEDIUM: 2,
            ExtractionQuality.HIGH: 3
        }
        
        min_level = quality_order[min_quality]
        return [elem for elem in elements if quality_order[elem.quality] >= min_level]
    
    def calculate_quality_metrics(self, elements: List[ContentElement]) -> Dict[str, Any]:
        """
        Calculate quality metrics for extracted elements.
        
        Args:
            elements: List of extracted elements
            
        Returns:
            Dictionary of quality metrics
        """
        if not elements:
            return {
                "avg_confidence": 0.0,
                "quality_distribution": {},
                "success_rate": 0.0
            }
        
        # Calculate average confidence
        avg_confidence = sum(elem.confidence_score for elem in elements) / len(elements)
        
        # Calculate quality distribution
        quality_dist = {}
        for quality in ExtractionQuality:
            count = sum(1 for elem in elements if elem.quality == quality)
            quality_dist[quality.value] = count
        
        # Calculate success rate (medium quality and above)
        successful = sum(1 for elem in elements 
                        if elem.quality in {ExtractionQuality.MEDIUM, ExtractionQuality.HIGH})
        success_rate = successful / len(elements)
        
        return {
            "avg_confidence": avg_confidence,
            "quality_distribution": quality_dist,
            "success_rate": success_rate,
            "total_elements": len(elements)
        }
    
    def _assess_extraction_quality(self, 
                                  element: ContentElement,
                                  original_element: Optional[LayoutElement] = None) -> ExtractionQuality:
        """
        Assess the quality of an extracted element.
        
        This is a base implementation that can be overridden by specific extractors.
        
        Args:
            element: Extracted content element
            original_element: Original layout element (if available)
            
        Returns:
            Quality assessment
        """
        # Base quality assessment using confidence score
        if element.confidence_score >= 0.9:
            return ExtractionQuality.HIGH
        elif element.confidence_score >= 0.7:
            return ExtractionQuality.MEDIUM
        elif element.confidence_score >= 0.5:
            return ExtractionQuality.LOW
        else:
            return ExtractionQuality.FAILED
    
    def _create_content_element(self,
                               element_type: ContentType,
                               confidence: float,
                               text_content: Optional[str] = None,
                               structured_data: Optional[Dict[str, Any]] = None,
                               binary_data: Optional[bytes] = None,
                               source_bbox: Optional[List[float]] = None,
                               page_number: Optional[int] = None,
                               processing_notes: Optional[List[str]] = None) -> ContentElement:
        """
        Create a ContentElement with proper quality assessment.
        
        Args:
            element_type: Type of content
            confidence: Confidence score
            text_content: Extracted text
            structured_data: Structured representation
            binary_data: Binary data
            source_bbox: Source bounding box
            page_number: Source page
            processing_notes: Processing notes
            
        Returns:
            ContentElement instance
        """
        element = ContentElement(
            element_id=f"{element_type.value}_{hash(str(text_content or structured_data or binary_data))}",
            element_type=element_type,
            text_content=text_content,
            structured_data=structured_data,
            binary_data=binary_data,
            confidence_score=confidence,
            source_bbox=source_bbox,
            page_number=page_number,
            processing_notes=processing_notes or []
        )
        
        # Assess quality
        element.quality = self._assess_extraction_quality(element)
        
        return element
    
    def __str__(self) -> str:
        """String representation of the extractor."""
        return f"{self.__class__.__name__}(name='{self.extractor_name}')"
    
    def __repr__(self) -> str:
        """Detailed representation for debugging."""
        return (f"{self.__class__.__name__}(name='{self.extractor_name}', "
                f"types={[t.value for t in self.supported_types]}, "
                f"threshold={self.min_confidence_threshold})")


class CompositeExtractor(BaseContentExtractor):
    """
    Composite extractor that combines multiple specialized extractors.
    
    This enables using different specialized extractors for different content types
    within a single extraction pipeline.
    """
    
    def __init__(self, 
                 extractors: List[BaseContentExtractor],
                 name: str = "composite_extractor"):
        # Get all supported types from component extractors
        all_types = set()
        for extractor in extractors:
            all_types.update(extractor.supported_types)
        
        super().__init__(
            extractor_name=name,
            supported_types=list(all_types)
        )
        self.extractors = extractors
    
    async def extract(self, 
                     document: Document,
                     target_types: Optional[List[ContentType]] = None,
                     **kwargs) -> ExtractionResult:
        """Extract content using all applicable component extractors."""
        import time
        start_time = time.perf_counter()
        
        all_elements = []
        all_warnings = []
        all_errors = []
        models_used = []
        
        # Determine which extractors to use
        extractors_to_use = []
        if target_types:
            for extractor in self.extractors:
                if any(extractor.can_extract(t) for t in target_types):
                    extractors_to_use.append(extractor)
        else:
            extractors_to_use = self.extractors
        
        # Run each applicable extractor
        for extractor in extractors_to_use:
            try:
                # Filter target types for this extractor
                extractor_targets = None
                if target_types:
                    extractor_targets = [t for t in target_types if extractor.can_extract(t)]
                
                result = await extractor.extract(
                    document=document,
                    target_types=extractor_targets,
                    **kwargs
                )
                
                all_elements.extend(result.elements)
                all_warnings.extend(result.warnings)
                all_errors.extend(result.errors)
                models_used.extend(result.models_used)
                
            except Exception as e:
                error_msg = f"Extractor {extractor.extractor_name} failed: {str(e)}"
                all_errors.append(error_msg)
                self.logger.error(error_msg)
        
        end_time = time.perf_counter()
        processing_time = (end_time - start_time) * 1000
        
        # Calculate metrics
        quality_metrics = self.calculate_quality_metrics(all_elements)
        
        return ExtractionResult(
            elements=all_elements,
            total_elements_found=len(all_elements),
            successful_extractions=len([e for e in all_elements if e.quality != ExtractionQuality.FAILED]),
            failed_extractions=len([e for e in all_elements if e.quality == ExtractionQuality.FAILED]),
            avg_confidence=quality_metrics["avg_confidence"],
            quality_distribution=quality_metrics["quality_distribution"],
            processing_time_ms=processing_time,
            models_used=list(set(models_used)),
            warnings=all_warnings,
            errors=all_errors
        ) 