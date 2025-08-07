"""
Enhanced Document Model for Multi-Modal Content

This module provides the enhanced Document model that supports multi-modal content
including text, images, tables, and layout information. This is a significant
upgrade from the basic text-only Document model.
"""

from typing import Dict, List, Optional, Any, Union, Tuple
from pydantic import BaseModel, Field, validator
from enum import Enum
from datetime import datetime
import uuid


class ContentType(Enum):
    """Types of content elements that can be found in documents."""
    TEXT = "text"
    IMAGE = "image"
    TABLE = "table"
    FIGURE = "figure"
    CAPTION = "caption"
    HEADER = "header"
    FOOTER = "footer"
    TITLE = "title"
    LIST = "list"
    EQUATION = "equation"
    REFERENCE = "reference"


class LayoutElement(BaseModel):
    """
    Represents a layout element within a document with position and content information.
    
    This class encapsulates both the geometric and semantic information about
    document elements, enabling layout-aware processing and chunking.
    """
    element_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    element_type: ContentType = Field(description="Type of the content element")
    bbox: List[float] = Field(description="Bounding box [x0, y0, x1, y1] in document coordinates")
    confidence: float = Field(ge=0.0, le=1.0, description="Confidence score for the element detection")
    
    # Content data - only one should be populated based on element_type
    text: Optional[str] = Field(None, description="Text content for text elements")
    image_data: Optional[bytes] = Field(None, description="Binary image data for image elements") 
    table_html: Optional[str] = Field(None, description="HTML representation of table structure")
    table_data: Optional[List[List[str]]] = Field(None, description="Structured table data as 2D list")
    
    # Hierarchical relationships
    parent_id: Optional[str] = Field(None, description="ID of parent element (e.g., caption -> figure)")
    children_ids: List[str] = Field(default_factory=list, description="IDs of child elements")
    
    # Page and position information
    page_number: Optional[int] = Field(None, description="Page number where element appears")
    reading_order: Optional[int] = Field(None, description="Reading order within the page")
    
    class Config:
        arbitrary_types_allowed = True
        
    @validator('bbox')
    def validate_bbox(cls, v):
        """Ensure bbox has exactly 4 coordinates."""
        if len(v) != 4:
            raise ValueError("Bounding box must have exactly 4 coordinates [x0, y0, x1, y1]")
        if v[0] >= v[2] or v[1] >= v[3]:
            raise ValueError("Invalid bounding box: x0 < x1 and y0 < y1 required")
        return v


class DocumentMetadata(BaseModel):
    """
    Rich metadata for documents including processing information and provenance.
    """
    # Source information
    source_file: Optional[str] = Field(None, description="Original file path")
    source_url: Optional[str] = Field(None, description="Original URL if web-sourced")
    file_size: Optional[int] = Field(None, description="File size in bytes")
    file_hash: Optional[str] = Field(None, description="Content hash for deduplication")
    mime_type: Optional[str] = Field(None, description="MIME type of the source file")
    
    # Document properties
    title: Optional[str] = Field(None, description="Document title")
    author: Optional[str] = Field(None, description="Document author")
    creation_date: Optional[datetime] = Field(None, description="Document creation date")
    modification_date: Optional[datetime] = Field(None, description="Last modification date")
    language: Optional[str] = Field(None, description="Document language (ISO 639-1 code)")
    
    # Content statistics
    page_count: Optional[int] = Field(None, description="Number of pages")
    word_count: Optional[int] = Field(None, description="Total word count")
    character_count: Optional[int] = Field(None, description="Total character count")
    
    # Processing metadata
    document_type: Optional[str] = Field(None, description="Detected document type")
    quality_score: Optional[float] = Field(None, ge=0.0, le=1.0, description="Content quality score")
    
    # Custom metadata
    custom: Dict[str, Any] = Field(default_factory=dict, description="Custom metadata fields")


class ProcessingInfo(BaseModel):
    """
    Information about how the document was processed, for debugging and optimization.
    """
    processing_version: str = Field(default="2.0", description="Version of processing pipeline")
    processed_at: datetime = Field(default_factory=datetime.utcnow)
    processing_time_ms: Optional[float] = Field(None, description="Processing time in milliseconds")
    
    # Processing steps applied
    ocr_applied: bool = Field(False, description="Whether OCR was applied")
    layout_detection_applied: bool = Field(False, description="Whether layout detection was used")
    table_extraction_applied: bool = Field(False, description="Whether table extraction was used")
    
    # Processing models used
    ocr_model: Optional[str] = Field(None, description="OCR model identifier")
    layout_model: Optional[str] = Field(None, description="Layout detection model identifier")
    table_model: Optional[str] = Field(None, description="Table extraction model identifier")
    
    # Processing statistics
    elements_detected: int = Field(0, description="Number of layout elements detected")
    tables_extracted: int = Field(0, description="Number of tables extracted")
    images_extracted: int = Field(0, description="Number of images extracted")
    
    # Error information
    warnings: List[str] = Field(default_factory=list, description="Processing warnings")
    errors: List[str] = Field(default_factory=list, description="Processing errors")


class Document(BaseModel):
    """
    Enhanced document model with multi-modal support and layout awareness.
    
    This is a significant upgrade from the basic text-only Document model,
    supporting rich content types, layout information, and hierarchical
    document structure.
    """
    # Core identification
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    
    # Primary content - always present
    content: str = Field(description="Primary text content of the document")
    
    # Enhanced metadata and processing info
    metadata: DocumentMetadata = Field(default_factory=DocumentMetadata)
    processing_info: ProcessingInfo = Field(default_factory=ProcessingInfo)
    
    # Multi-modal content
    layout_elements: List[LayoutElement] = Field(
        default_factory=list,
        description="Layout elements with position and content information"
    )
    
    # Document structure and relationships
    chunk_index: Optional[int] = Field(None, description="Index if this is a chunk of a larger document")
    parent_doc_id: Optional[str] = Field(None, description="ID of parent document if this is a chunk")
    chunk_type: Optional[str] = Field(None, description="Type of chunk (e.g., 'semantic', 'page', 'section')")
    
    # Extracted entities and relationships (for future graph RAG)
    entities: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Extracted entities for knowledge graph construction"
    )
    relationships: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Extracted relationships between entities"
    )
    
    # Quality and relevance scores
    content_quality_score: Optional[float] = Field(
        None, ge=0.0, le=1.0,
        description="Quality score for the content"
    )
    importance_score: Optional[float] = Field(
        None, ge=0.0, le=1.0,
        description="Importance score within the document"
    )
    
    class Config:
        arbitrary_types_allowed = True
        
    def get_text_elements(self) -> List[LayoutElement]:
        """Get all text-based layout elements."""
        return [elem for elem in self.layout_elements 
                if elem.element_type in {ContentType.TEXT, ContentType.TITLE, ContentType.HEADER}]
    
    def get_table_elements(self) -> List[LayoutElement]:
        """Get all table layout elements."""
        return [elem for elem in self.layout_elements if elem.element_type == ContentType.TABLE]
    
    def get_image_elements(self) -> List[LayoutElement]:
        """Get all image and figure layout elements."""
        return [elem for elem in self.layout_elements 
                if elem.element_type in {ContentType.IMAGE, ContentType.FIGURE}]
    
    def get_element_by_id(self, element_id: str) -> Optional[LayoutElement]:
        """Get a layout element by its ID."""
        for elem in self.layout_elements:
            if elem.element_id == element_id:
                return elem
        return None
    
    def get_elements_in_bbox(self, bbox: List[float], overlap_threshold: float = 0.5) -> List[LayoutElement]:
        """
        Get all layout elements that overlap with the given bounding box.
        
        Args:
            bbox: Bounding box [x0, y0, x1, y1]
            overlap_threshold: Minimum overlap ratio to consider
            
        Returns:
            List of overlapping layout elements
        """
        overlapping = []
        for elem in self.layout_elements:
            overlap_ratio = self._calculate_bbox_overlap(bbox, elem.bbox)
            if overlap_ratio >= overlap_threshold:
                overlapping.append(elem)
        return overlapping
    
    def _calculate_bbox_overlap(self, bbox1: List[float], bbox2: List[float]) -> float:
        """Calculate overlap ratio between two bounding boxes."""
        x_overlap = max(0, min(bbox1[2], bbox2[2]) - max(bbox1[0], bbox2[0]))
        y_overlap = max(0, min(bbox1[3], bbox2[3]) - max(bbox1[1], bbox2[1]))
        overlap_area = x_overlap * y_overlap
        
        area1 = (bbox1[2] - bbox1[0]) * (bbox1[3] - bbox1[1])
        area2 = (bbox2[2] - bbox2[0]) * (bbox2[3] - bbox2[1])
        union_area = area1 + area2 - overlap_area
        
        return overlap_area / union_area if union_area > 0 else 0.0
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for serialization."""
        return self.dict()
    
    @classmethod
    def from_legacy_document(cls, legacy_doc: Any) -> "Document":
        """
        Convert from the legacy Document format to the enhanced format.
        
        Args:
            legacy_doc: Legacy document with basic id, content, metadata structure
            
        Returns:
            Enhanced Document instance
        """
        # Extract basic fields
        doc_id = getattr(legacy_doc, 'id', str(uuid.uuid4()))
        content = getattr(legacy_doc, 'content', '')
        legacy_metadata = getattr(legacy_doc, 'metadata', {})
        
        # Create enhanced metadata
        metadata = DocumentMetadata()
        if 'source_file' in legacy_metadata:
            metadata.source_file = legacy_metadata['source_file']
        if 'page_number' in legacy_metadata:
            metadata.page_count = legacy_metadata.get('page_number', 1)
        if 'chunk_number' in legacy_metadata:
            metadata.custom['chunk_number'] = legacy_metadata['chunk_number']
        
        # Copy over any remaining metadata
        for key, value in legacy_metadata.items():
            if not hasattr(metadata, key):
                metadata.custom[key] = value
        
        return cls(
            id=doc_id,
            content=content,
            metadata=metadata
        )
    
    def __str__(self) -> str:
        """String representation showing content preview and element count."""
        content_preview = self.content[:100] + "..." if len(self.content) > 100 else self.content
        return f"Document(id='{self.id[:8]}...', content='{content_preview}', elements={len(self.layout_elements)})"
    
    def __repr__(self) -> str:
        """Detailed representation for debugging."""
        return (f"Document(id='{self.id}', content_length={len(self.content)}, "
                f"layout_elements={len(self.layout_elements)}, "
                f"tables={len(self.get_table_elements())}, "
                f"images={len(self.get_image_elements())})") 