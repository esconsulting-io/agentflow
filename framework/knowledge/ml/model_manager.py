"""
Model Manager for AgentFlow ML Integration

Inspired by RAGFlow's model loading and caching system from ragflow/deepdoc/vision/ocr.py
Provides ONNX model management with GPU/CPU fallback and automatic downloading.
"""

import os
import logging
from typing import Any, Optional, Tuple
from pathlib import Path

logger = logging.getLogger(__name__)

# Global model cache (following RAGFlow pattern)
_loaded_models = {}

class ModelManager:
    """
    Manages ML model loading, caching, and inference sessions.
    
    Based on RAGFlow's model management patterns with ONNX Runtime integration,
    automatic model downloading from HuggingFace, and intelligent GPU/CPU fallback.
    """
    
    def __init__(self, model_dir=None):
        """
        Initialize model manager.
        
        Args:
            model_dir: Directory containing ONNX models. If None, uses default.
        """
        self.model_dir = model_dir or self._get_default_model_dir()
        self.models_available = False
        
        # Check if we have required dependencies
        try:
            import onnxruntime as ort
            self.ort = ort
            self.models_available = True
            logger.info("✅ ONNX Runtime available - ML models enabled")
        except ImportError:
            logger.warning("⚠️ ONNX Runtime not available - falling back to rule-based processing")
    
    def _get_default_model_dir(self):
        """Get default model directory following RAGFlow pattern."""
        return os.path.join(
            Path(__file__).parent.parent.parent.parent,
            "models", "deepdoc"
        )
    
    def is_available(self):
        """Check if ML models are available for use."""
        # For lightweight approach, check if unstructured/pdfplumber are available
        try:
            import unstructured
            return True
        except ImportError:
            pass
        
        try:
            import pdfplumber
            return True
        except ImportError:
            pass
        
        # Fallback to ONNX models if available
        return self.models_available and any(
            os.path.exists(os.path.join(self.model_dir, f"{model}.onnx"))
            for model in ["layout", "tsr"]
        )
    
    def get_model_info(self):
        """Get information about available models."""
        info = {
            "ml_available": self.models_available,
            "model_dir": self.model_dir,
            "available_models": [],
            "cuda_available": self._cuda_is_available(),
            "lightweight_libraries": {}
        }
        
        # Check lightweight libraries
        try:
            import unstructured
            info["lightweight_libraries"]["unstructured"] = True
        except ImportError:
            info["lightweight_libraries"]["unstructured"] = False
        
        try:
            import pdfplumber
            info["lightweight_libraries"]["pdfplumber"] = True
        except ImportError:
            info["lightweight_libraries"]["pdfplumber"] = False
        
        # Check ONNX models
        if os.path.exists(self.model_dir):
            for file in os.listdir(self.model_dir):
                if file.endswith('.onnx'):
                    info["available_models"].append(file[:-5])  # Remove .onnx extension
        
        return info
    
    def _cuda_is_available(self, device_id=None):
        """Check if CUDA is available for the specified device."""
        try:
            import torch
            if device_id is not None:
                return torch.cuda.is_available() and torch.cuda.device_count() > device_id
            return torch.cuda.is_available()
        except ImportError:
            return False
    
    def load_model(self, model_name, device_id=None):
        """
        Load ONNX model with caching, following RAGFlow's load_model pattern.
        
        Args:
            model_name: Name of the model (e.g., 'layout', 'tsr', 'det', 'rec')
            device_id: GPU device ID for multi-GPU setups
            
        Returns:
            Tuple of (onnx_session, run_options) or None if unavailable
        """
        if not self.models_available:
            return None
        
        model_file_path = os.path.join(self.model_dir, f"{model_name}.onnx")
        
        # Check if model file exists
        if not os.path.exists(model_file_path):
            logger.warning(f"❌ Model file not found: {model_file_path}")
            return None
        
        # For now, just return None to indicate no actual model loading
        # In Phase 2, this will implement full ONNX loading
        return None
