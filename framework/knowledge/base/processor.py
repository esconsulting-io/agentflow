"""
Base Document Processor Interface

This module provides the foundational interfaces for document processing,
enabling composable processing pipelines with error handling and metrics.
"""

from abc import ABC, abstractmethod
from typing import List, Dict, Any, Optional, Union, AsyncGenerator
from pydantic import BaseModel, Field
from enum import Enum
import time
import logging

from .document import Document


class ProcessingStage(Enum):
    """Stages of document processing pipeline."""
    LOAD = "load"
    OCR = "ocr"
    LAYOUT_DETECTION = "layout_detection"
    TABLE_EXTRACTION = "table_extraction"
    IMAGE_EXTRACTION = "image_extraction"
    TEXT_EXTRACTION = "text_extraction"
    CHUNKING = "chunking"
    EMBEDDING = "embedding"


class ProcessingError(Exception):
    """Custom exception for document processing errors."""
    
    def __init__(self, 
                 message: str, 
                 stage: ProcessingStage,
                 document_id: Optional[str] = None,
                 recoverable: bool = True):
        super().__init__(message)
        self.stage = stage
        self.document_id = document_id
        self.recoverable = recoverable


class ProcessingResult(BaseModel):
    """
    Result of document processing with success/failure information and metrics.
    """
    success: bool = Field(description="Whether processing succeeded")
    documents: List[Document] = Field(default_factory=list, description="Processed documents")
    
    # Processing metrics
    processing_time_ms: float = Field(description="Total processing time in milliseconds")
    stage_timings: Dict[str, float] = Field(default_factory=dict, description="Time per processing stage")
    
    # Error and warning information
    errors: List[str] = Field(default_factory=list, description="Processing errors")
    warnings: List[str] = Field(default_factory=list, description="Processing warnings")
    
    # Processing statistics
    input_size_bytes: Optional[int] = Field(None, description="Size of input data")
    output_elements: int = Field(0, description="Number of output elements")
    
    # Quality metrics
    confidence_scores: Dict[str, float] = Field(default_factory=dict, description="Confidence scores per stage")
    quality_score: Optional[float] = Field(None, ge=0.0, le=1.0, description="Overall quality score")


class BaseDocumentProcessor(ABC):
    """
    Base interface for document processors.
    
    This interface defines the contract for all document processors, enabling
    composable processing pipelines with consistent error handling and metrics.
    """
    
    def __init__(self, 
                 name: str,
                 version: str = "1.0",
                 enable_fallback: bool = True):
        self.name = name
        self.version = version
        self.enable_fallback = enable_fallback
        self.logger = logging.getLogger(f"{__name__}.{name}")
    
    @abstractmethod
    async def process(self, 
                     source: Union[str, bytes, Document],
                     **kwargs) -> ProcessingResult:
        """
        Process a document from various source types.
        
        Args:
            source: Source data - file path, binary data, or Document instance
            **kwargs: Additional processing parameters
            
        Returns:
            ProcessingResult with processed documents and metrics
            
        Raises:
            ProcessingError: When processing fails and is not recoverable
        """
        pass
    
    @abstractmethod
    async def process_batch(self, 
                           sources: List[Union[str, bytes, Document]],
                           **kwargs) -> List[ProcessingResult]:
        """
        Process multiple documents in batch for efficiency.
        
        Args:
            sources: List of source data
            **kwargs: Additional processing parameters
            
        Returns:
            List of ProcessingResult instances
        """
        pass
    
    def get_supported_formats(self) -> List[str]:
        """
        Get list of supported file formats/MIME types.
        
        Returns:
            List of supported formats (e.g., ['application/pdf', 'text/plain'])
        """
        return []
    
    def get_capabilities(self) -> Dict[str, Any]:
        """
        Get processor capabilities and configuration.
        
        Returns:
            Dictionary describing processor capabilities
        """
        return {
            "name": self.name,
            "version": self.version,
            "supported_formats": self.get_supported_formats(),
            "stages": [stage.value for stage in self.get_processing_stages()],
            "fallback_enabled": self.enable_fallback
        }
    
    def get_processing_stages(self) -> List[ProcessingStage]:
        """
        Get the processing stages this processor handles.
        
        Returns:
            List of ProcessingStage enums
        """
        return [ProcessingStage.TEXT_EXTRACTION]
    
    async def _measure_stage(self, 
                           stage: ProcessingStage,
                           func,
                           *args, **kwargs) -> tuple:
        """
        Measure execution time of a processing stage.
        
        Args:
            stage: Processing stage being measured
            func: Function to execute
            *args, **kwargs: Function arguments
            
        Returns:
            Tuple of (result, execution_time_ms)
        """
        start_time = time.perf_counter()
        try:
            result = await func(*args, **kwargs) if hasattr(func, '__await__') else func(*args, **kwargs)
            end_time = time.perf_counter()
            execution_time = (end_time - start_time) * 1000
            
            self.logger.debug(f"Stage {stage.value} completed in {execution_time:.2f}ms")
            return result, execution_time
            
        except Exception as e:
            end_time = time.perf_counter()
            execution_time = (end_time - start_time) * 1000
            
            self.logger.error(f"Stage {stage.value} failed after {execution_time:.2f}ms: {e}")
            raise ProcessingError(
                message=f"Processing failed in stage {stage.value}: {str(e)}",
                stage=stage,
                recoverable=self.enable_fallback
            )
    
    def _create_error_result(self, 
                           error: Exception,
                           processing_time_ms: float = 0.0) -> ProcessingResult:
        """
        Create a ProcessingResult for error cases.
        
        Args:
            error: The exception that occurred
            processing_time_ms: Time spent before error
            
        Returns:
            ProcessingResult indicating failure
        """
        return ProcessingResult(
            success=False,
            processing_time_ms=processing_time_ms,
            errors=[str(error)]
        )
    
    def _should_retry(self, error: ProcessingError) -> bool:
        """
        Determine if processing should be retried after an error.
        
        Args:
            error: The processing error that occurred
            
        Returns:
            True if retry should be attempted
        """
        return error.recoverable and self.enable_fallback
    
    def __str__(self) -> str:
        """String representation of the processor."""
        return f"{self.__class__.__name__}(name='{self.name}', version='{self.version}')"
    
    def __repr__(self) -> str:
        """Detailed representation for debugging."""
        return (f"{self.__class__.__name__}(name='{self.name}', version='{self.version}', "
                f"formats={self.get_supported_formats()}, stages={[s.value for s in self.get_processing_stages()]})")


class CompositeProcessor(BaseDocumentProcessor):
    """
    Composite processor that chains multiple processors together.
    
    This enables building complex processing pipelines from simpler components.
    """
    
    def __init__(self, 
                 processors: List[BaseDocumentProcessor],
                 name: str = "composite",
                 stop_on_error: bool = False):
        super().__init__(name=name)
        self.processors = processors
        self.stop_on_error = stop_on_error
    
    async def process(self, 
                     source: Union[str, bytes, Document],
                     **kwargs) -> ProcessingResult:
        """Process through the entire processor chain."""
        start_time = time.perf_counter()
        
        # Start with the source
        current_documents = [source] if not isinstance(source, Document) else [source]
        all_errors = []
        all_warnings = []
        stage_timings = {}
        
        try:
            for processor in self.processors:
                processor_results = []
                
                # Process each document through this processor
                for doc in current_documents:
                    try:
                        result = await processor.process(doc, **kwargs)
                        processor_results.extend(result.documents)
                        
                        # Collect metrics
                        all_errors.extend(result.errors)
                        all_warnings.extend(result.warnings)
                        
                        # Merge stage timings
                        for stage, timing in result.stage_timings.items():
                            stage_timings[f"{processor.name}_{stage}"] = timing
                            
                    except ProcessingError as e:
                        if self.stop_on_error:
                            raise
                        all_errors.append(str(e))
                        self.logger.warning(f"Processor {processor.name} failed: {e}")
                
                # Update current documents for next processor
                if processor_results:
                    current_documents = processor_results
                elif self.stop_on_error:
                    raise ProcessingError(
                        message=f"No documents produced by {processor.name}",
                        stage=ProcessingStage.TEXT_EXTRACTION
                    )
            
            end_time = time.perf_counter()
            total_time = (end_time - start_time) * 1000
            
            return ProcessingResult(
                success=len(current_documents) > 0,
                documents=[doc for doc in current_documents if isinstance(doc, Document)],
                processing_time_ms=total_time,
                stage_timings=stage_timings,
                errors=all_errors,
                warnings=all_warnings,
                output_elements=sum(len(doc.layout_elements) for doc in current_documents if isinstance(doc, Document))
            )
            
        except Exception as e:
            end_time = time.perf_counter()
            total_time = (end_time - start_time) * 1000
            return self._create_error_result(e, total_time)
    
    async def process_batch(self, 
                           sources: List[Union[str, bytes, Document]],
                           **kwargs) -> List[ProcessingResult]:
        """Process batch through the processor chain."""
        results = []
        for source in sources:
            result = await self.process(source, **kwargs)
            results.append(result)
        return results
    
    def get_supported_formats(self) -> List[str]:
        """Get union of all supported formats from component processors."""
        formats = set()
        for processor in self.processors:
            formats.update(processor.get_supported_formats())
        return list(formats)
    
    def get_processing_stages(self) -> List[ProcessingStage]:
        """Get union of all processing stages from component processors."""
        stages = set()
        for processor in self.processors:
            stages.update(processor.get_processing_stages())
        return list(stages) 