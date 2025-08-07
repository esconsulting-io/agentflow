"""
Base Recognizer for AgentFlow ML Integration

Based on RAGFlow's recognizer.py architecture, provides common functionality
for ONNX-based computer vision models with coordinate processing and sorting.
"""

import logging
from typing import List, Dict, Optional
from functools import cmp_to_key
import numpy as np

logger = logging.getLogger(__name__)

class BaseRecognizer:
    """
    Base class for ML-powered document analysis following RAGFlow's Recognizer pattern.
    
    Provides common functionality for ONNX model inference, coordinate processing,
    and result sorting/filtering used by layout detection and table recognition.
    """
    
    def __init__(self, label_list, model_name, model_manager=None):
        """
        Initialize recognizer with ONNX model.
        
        Args:
            label_list: List of class labels for the model output
            model_name: Name of the ONNX model file (without .onnx extension)
            model_manager: ModelManager instance, creates default if None
        """
        from .model_manager import ModelManager
        
        self.label_list = label_list
        self.model_name = model_name
        self.model_manager = model_manager or ModelManager()
        
        # Load ONNX model
        model_result = self.model_manager.load_model(model_name)
        if model_result:
            self.ort_sess, self.run_options = model_result
            logger.info(f"✅ {model_name} model loaded successfully")
        else:
            self.ort_sess = None
            logger.warning(f"⚠️ {model_name} model not available - using fallback")
    
    def is_available(self):
        """Check if ML model is loaded and available."""
        return self.ort_sess is not None
    
    @staticmethod
    def sort_Y_firstly(arr, threshold):
        """
        Sort elements by Y coordinate first, then X coordinate (RAGFlow pattern).
        
        Used for reading order - top to bottom, then left to right.
        """
        def cmp(c1, c2):
            diff = c1["top"] - c2["top"]
            if abs(diff) < threshold:
                diff = c1["x0"] - c2["x0"]
            return diff
        
        return sorted(arr, key=cmp_to_key(cmp))
    
    @staticmethod
    def filter_by_confidence(elements, threshold=0.5):
        """Filter elements by confidence score."""
        return [elem for elem in elements if elem.get("score", 0) >= threshold]
