"""
Machine Learning Integration for AgentFlow

This module provides ML-powered document understanding capabilities inspired by RAGFlow,
including layout detection, table structure recognition, and OCR functionality.
"""

from .model_manager import ModelManager
from .recognizer import BaseRecognizer
from .layout_recognizer import MLLayoutDetector
from .table_recognizer import MLTableExtractor

__all__ = [
    "ModelManager",
    "BaseRecognizer", 
    "MLLayoutDetector",
    "MLTableExtractor"
]
