"""
Vision-Based Document Processing

This module provides enhanced vision capabilities for document understanding,
building on the existing VisionAnalyzer foundation with structured layout
detection, table recognition, and OCR fallbacks.
"""

from framework.knowledge.processors.vision.document_vision_processor import DocumentVisionProcessor
from framework.knowledge.processors.vision.layout_detector import LayoutDetector
from framework.knowledge.processors.vision.table_extractor import TableExtractor

__all__ = ["DocumentVisionProcessor", "LayoutDetector", "TableExtractor"]
