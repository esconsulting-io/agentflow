"""
Enhanced PDF Processing Configuration

This module manages configuration for the enhanced PDF processing system
with the open-source Sycamore library.
"""

import os
from typing import Optional, Literal
from pydantic_settings import BaseSettings
from pydantic import Field, field_validator, ConfigDict


class EnhancedPDFConfig(BaseSettings):
    """Configuration for enhanced PDF processing."""
    
    # Hybrid Processing Strategy
    hybrid_threshold: int = Field(1, description="Page threshold for hybrid processing")
    max_pages_sycamore: int = Field(50, description="Maximum pages for Sycamore processing")
    
    # Vision API Configuration
    vision_quality: Literal["low", "high", "auto"] = Field("high", description="Vision API quality setting")
    vision_max_resolution: int = Field(2048, description="Max resolution for vision processing")
    
    # Processing Limits
    max_file_size_mb: int = Field(50, description="Maximum file size in MB")
    processing_timeout: int = Field(300, description="Processing timeout in seconds")
    max_text_length: int = Field(100_000, description="Maximum text length")
    
    # OCR Configuration
    tesseract_config: str = Field("--oem 3 --psm 6", description="Tesseract configuration")
    ocr_languages: str = Field("eng", description="OCR languages")
    
    # Local Processing
    ray_num_cpus: Optional[int] = Field(None, description="Number of CPUs for Ray")
    ray_memory_gb: Optional[int] = Field(None, description="Memory in GB for Ray")
    
    # Aryn Service Configuration (will be read from environment)
    aryn_api_key: Optional[str] = Field(None, description="Aryn API key")
    aryn_partitioning_service: bool = Field(False, description="Use Aryn cloud service")
    
    @property
    def has_aryn_credentials(self) -> bool:
        """Check if Aryn credentials are available."""
        return bool(self.aryn_api_key)
    
    @property 
    def use_aryn_service(self) -> bool:
        """Check if Aryn service should be used."""
        return self.has_aryn_credentials and self.aryn_partitioning_service
    
    @field_validator("hybrid_threshold")
    @classmethod
    def validate_hybrid_threshold(cls, v):
        """Ensure hybrid threshold is positive."""
        if v < 1:
            raise ValueError("hybrid_threshold must be at least 1")
        return v

    @field_validator("vision_quality")
    @classmethod
    def validate_vision_quality(cls, v):
        """Ensure vision quality is valid."""
        if v not in ["low", "high", "auto"]:
            raise ValueError("vision_quality must be one of: low, high, auto")
        return v

    @field_validator("max_file_size_mb")
    @classmethod
    def validate_max_file_size(cls, v):
        """Ensure file size limit is reasonable."""
        if v <= 0:
            raise ValueError("max_file_size_mb must be positive")
        return v

    model_config = ConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_prefix="PDF_"
    )


# Global configuration instance
pdf_config = EnhancedPDFConfig()


def get_processing_strategy_info() -> dict:
    """Get information about the current processing strategy configuration."""
    return {
        "hybrid_threshold": pdf_config.hybrid_threshold,
        "max_pages_sycamore": pdf_config.max_pages_sycamore,
        "vision_quality": pdf_config.vision_quality,
        "max_file_size_mb": pdf_config.max_file_size_mb,
        "strategy_mapping": {
            f"1-{pdf_config.hybrid_threshold} pages": "OpenAI Vision API",
            f"{pdf_config.hybrid_threshold + 1}-{pdf_config.max_pages_sycamore} pages": "Open Source Sycamore",
            f"{pdf_config.max_pages_sycamore + 1}+ pages": "Traditional PyMuPDF (fallback)"
        }
    }


def validate_environment() -> dict:
    """Validate the current environment configuration."""
    issues = []
    recommendations = []
    
    # Check system dependencies
    try:
        import pytesseract
        pytesseract.get_tesseract_version()
    except Exception:
        issues.append("Tesseract OCR not found - OCR features will be limited")
        recommendations.append("Install Tesseract: 'brew install tesseract' (macOS) or 'apt-get install tesseract-ocr' (Ubuntu)")
    
    try:
        import ray
    except ImportError:
        issues.append("Ray not installed - local Sycamore processing will be limited")
        recommendations.append("Ray will be installed automatically with sycamore-ai")
    
    try:
        from pdf2image import convert_from_path
    except ImportError:
        issues.append("pdf2image not available - PDF to image conversion will fail")
        recommendations.append("Install poppler: 'brew install poppler' (macOS) or 'apt-get install poppler-utils' (Ubuntu)")
    
    return {
        "config": pdf_config.dict(),
        "issues": issues,
        "recommendations": recommendations,
        "strategy_info": get_processing_strategy_info()
    }


# Environment setup documentation
ENVIRONMENT_SETUP_DOCS = """
# Enhanced PDF Processing Environment Setup

## Required Environment Variables

Add these to your .env file or environment:

```bash
# Aryn DocParse Integration (Sign up at https://www.aryn.ai/get-started)
ARYN_API_KEY=your_aryn_api_key_here
ARYN_PARTITIONING_SERVICE=true  # Use cloud service vs local processing

# Hybrid Processing Strategy
HYBRID_PDF_THRESHOLD=1           # Pages threshold: ≤1 page → Vision API, >1 page → Sycamore
PDF_MAX_PAGES_SYCAMORE=50        # Maximum pages for Sycamore (larger files use fallback)

# Vision API Configuration
PDF_VISION_QUALITY=high          # Vision API image quality: 'low', 'high', 'auto'
```

## Processing Strategy

The system automatically chooses the best processing method:

1. **Single-page PDFs** → OpenAI Vision API
2. **Multi-page PDFs (2-50 pages)** → Aryn Sycamore DocParse  
3. **Large PDFs (50+ pages)** → Traditional PyMuPDF
"""