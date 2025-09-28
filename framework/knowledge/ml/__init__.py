"""
Machine Learning Integration for AgentFlow

This module provides ML-powered document understanding capabilities inspired by RAGFlow,
including layout detection, table structure recognition, and OCR functionality.
"""

from framework.knowledge.ml.layout_recognizer import MLLayoutDetector
from framework.knowledge.ml.model_manager import ModelManager
from framework.knowledge.ml.recognizer import BaseRecognizer
from framework.knowledge.ml.table_recognizer import MLTableExtractor

__all__ = ["ModelManager", "BaseRecognizer", "MLLayoutDetector", "MLTableExtractor"]
