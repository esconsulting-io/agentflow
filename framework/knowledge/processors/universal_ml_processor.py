"""
Universal ML Document Processor

Provides unified ML-powered document processing for all supported file types.
Integrates layout detection, table extraction, and content enhancement across
PDF, DOCX, PowerPoint, Excel, HTML, text files, and more.
"""

import logging
from typing import List, Dict, Any, Optional, Union, Tuple
from pathlib import Path
import asyncio

logger = logging.getLogger(__name__)

class UniversalMLProcessor:
    """
    Universal ML processor for all document types using lightweight libraries.
    
    Provides consistent ML processing across PDF, Office documents, web content,
    text files, and more using the unstructured library and specialized extractors.
    """
    
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        """Initialize universal ML processor."""
        self.config = config or {}
        
        # Initialize ML components
        try:
            from ..ml.model_manager import ModelManager
            from ..ml.layout_recognizer import MLLayoutDetector
            from ..ml.table_recognizer import MLTableExtractor
            
            self.model_manager = ModelManager()
            self.layout_detector = MLLayoutDetector(self.model_manager)
            self.table_extractor = MLTableExtractor(self.model_manager)
            self.ml_available = True
            
            logger.info("✅ UniversalMLProcessor initialized with ML components")
        except ImportError as e:
            logger.warning(f"⚠️ ML components not available: {e}")
            self.ml_available = False
    
    def is_available(self) -> bool:
        """Check if ML processing is available."""
        return self.ml_available
    
    def get_supported_formats(self) -> List[str]:
        """Get list of supported file formats."""
        return [
            # Office documents
            '.docx', '.doc', '.pptx', '.ppt', '.xlsx', '.xls',
            # Web content  
            '.html', '.htm', '.xml',
            # Text formats
            '.txt', '.rtf', '.md', '.markdown',
            # Data formats
            '.csv', '.tsv', '.json',
            # Other formats
            '.pdf', '.epub', '.msg', '.eml'
        ]
    
    def should_process_file(self, file_path: Union[str, Path]) -> bool:
        """Check if a file should be processed with ML."""
        file_path = Path(file_path)
        extension = file_path.suffix.lower()
        return extension in self.get_supported_formats()
    
    async def process_document(self, 
                             file_path: Union[str, Path], 
                             enable_layout_detection: bool = True,
                             enable_table_extraction: bool = True,
                             confidence_threshold: float = 0.5) -> Dict[str, Any]:
        """
        Process a document with ML capabilities.
        
        Args:
            file_path: Path to the document to process
            enable_layout_detection: Extract layout elements (titles, headers, etc.)
            enable_table_extraction: Extract tables and structure them
            confidence_threshold: Minimum confidence for ML results
            
        Returns:
            Dictionary containing extracted elements, tables, and metadata
        """
        if not self.is_available():
            logger.warning("ML processing not available - returning empty results")
            return {'layout_elements': [], 'tables': [], 'metadata': {}}
        
        file_path = Path(file_path)
        
        if not self.should_process_file(file_path):
            logger.debug(f"File type {file_path.suffix} not supported for ML processing")
            return {'layout_elements': [], 'tables': [], 'metadata': {}}
        
        logger.info(f"Processing {file_path} with ML inference")
        
        results = {
            'layout_elements': [],
            'tables': [], 
            'metadata': {
                'file_path': str(file_path),
                'file_type': file_path.suffix.lower(),
                'processing_method': 'ml_universal'
            }
        }
        
        try:
            # Run layout detection and table extraction in parallel
            tasks = []
            
            if enable_layout_detection:
                tasks.append(self._process_layout(file_path, confidence_threshold))
            
            if enable_table_extraction:
                tasks.append(self._process_tables(file_path, confidence_threshold))
            
            if tasks:
                task_results = await asyncio.gather(*tasks, return_exceptions=True)
                
                # Process layout results
                if enable_layout_detection and len(task_results) > 0:
                    layout_result = task_results[0]
                    if not isinstance(layout_result, Exception) and layout_result:
                        results['layout_elements'] = layout_result
                        results['metadata']['layout_elements_count'] = len(layout_result)
                
                # Process table results
                if enable_table_extraction:
                    table_index = 1 if enable_layout_detection else 0
                    if len(task_results) > table_index:
                        table_result = task_results[table_index]
                        if not isinstance(table_result, Exception) and table_result:
                            results['tables'] = table_result
                            results['metadata']['tables_count'] = len(table_result)
            
            logger.info(f"ML processing complete for {file_path}: "
                       f"{len(results['layout_elements'])} elements, "
                       f"{len(results['tables'])} tables")
            
        except Exception as e:
            logger.error(f"Error in ML processing for {file_path}: {e}")
            results['metadata']['processing_error'] = str(e)
        
        return results
    
    async def _process_layout(self, file_path: Path, threshold: float) -> List[Dict[str, Any]]:
        """Process layout elements for a document."""
        try:
            layout_results = await self.layout_detector.detect_layout_ml([file_path], threshold)
            if layout_results and len(layout_results) > 0:
                return layout_results[0]  # First file's results
        except Exception as e:
            logger.debug(f"Layout detection failed for {file_path}: {e}")
        return []
    
    async def _process_tables(self, file_path: Path, threshold: float) -> List[Dict[str, Any]]:
        """Process tables for a document.""" 
        try:
            table_results = await self.table_extractor.extract_tables_ml([file_path], threshold)
            if table_results and len(table_results) > 0:
                return table_results[0]  # First file's results
        except Exception as e:
            logger.debug(f"Table extraction failed for {file_path}: {e}")
        return []
    
    def get_file_type_capabilities(self, file_path: Union[str, Path]) -> Dict[str, bool]:
        """
        Get ML processing capabilities for a specific file type.
        
        Returns what types of processing make sense for this file format.
        """
        file_path = Path(file_path)
        extension = file_path.suffix.lower()
        
        # Define capabilities by file type
        capabilities = {
            # Office documents - full capabilities
            '.docx': {'layout': True, 'tables': True, 'images': True},
            '.doc': {'layout': True, 'tables': True, 'images': True},
            '.pptx': {'layout': True, 'tables': True, 'images': True},
            '.ppt': {'layout': True, 'tables': True, 'images': True},
            '.xlsx': {'layout': False, 'tables': True, 'images': False},
            '.xls': {'layout': False, 'tables': True, 'images': False},
            
            # Web content - good for layout
            '.html': {'layout': True, 'tables': True, 'images': False},
            '.htm': {'layout': True, 'tables': True, 'images': False},
            '.xml': {'layout': True, 'tables': False, 'images': False},
            
            # Text formats - basic layout only
            '.txt': {'layout': True, 'tables': False, 'images': False},
            '.rtf': {'layout': True, 'tables': True, 'images': False},
            '.md': {'layout': True, 'tables': True, 'images': False},
            '.markdown': {'layout': True, 'tables': True, 'images': False},
            
            # Data formats - tables primarily
            '.csv': {'layout': False, 'tables': True, 'images': False},
            '.tsv': {'layout': False, 'tables': True, 'images': False},
            '.json': {'layout': True, 'tables': False, 'images': False},
            
            # PDF - full capabilities
            '.pdf': {'layout': True, 'tables': True, 'images': True},
            
            # Other formats
            '.epub': {'layout': True, 'tables': True, 'images': False},
            '.msg': {'layout': True, 'tables': False, 'images': False},
            '.eml': {'layout': True, 'tables': False, 'images': False},
        }
        
        return capabilities.get(extension, {'layout': False, 'tables': False, 'images': False})
    
    async def enhance_document_content(self, 
                                     content: str, 
                                     file_path: Union[str, Path],
                                     ml_results: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        """
        Enhance document content with ML-extracted information.
        
        Args:
            content: Original document text content
            file_path: Path to the original file
            ml_results: Results from process_document()
            
        Returns:
            Tuple of (enhanced_content, enhanced_metadata)
        """
        file_path = Path(file_path)
        enhanced_metadata = {'ml_processing_applied': True}
        
        # Add table information to content
        tables = ml_results.get('tables', [])
        if tables:
            table_summaries = []
            for i, table in enumerate(tables):
                summary = f"\n[TABLE {i+1}] {table['shape'][0]} rows x {table['shape'][1]} columns"
                if 'headers' in table:
                    summary += f" | Headers: {', '.join(table['headers'][:3])}{'...' if len(table['headers']) > 3 else ''}"
                table_summaries.append(summary)
            
            enhanced_content = content + "\n\n=== EXTRACTED TABLES ===" + "".join(table_summaries)
            enhanced_metadata['extracted_tables_count'] = len(tables)
        else:
            enhanced_content = content
        
        # Add layout element information  
        layout_elements = ml_results.get('layout_elements', [])
        if layout_elements:
            # Count element types
            element_counts = {}
            for element in layout_elements:
                element_type = element.get('type', 'unknown')
                element_counts[element_type] = element_counts.get(element_type, 0) + 1
            
            enhanced_metadata['layout_elements'] = element_counts
        
        # Add file type specific metadata
        enhanced_metadata.update({
            'original_file_type': file_path.suffix.lower(),
            'ml_capabilities_used': self.get_file_type_capabilities(file_path)
        })
        
        return enhanced_content, enhanced_metadata


# Convenience functions for backward compatibility and easy integration

async def process_document_with_ml(file_path: Union[str, Path], 
                                 enable_layout_detection: bool = True,
                                 enable_table_extraction: bool = True,
                                 confidence_threshold: float = 0.5) -> Dict[str, Any]:
    """
    Convenience function to process a single document with ML.
    
    This is the main entry point for ML document processing from knowledge sources.
    """
    processor = UniversalMLProcessor()
    return await processor.process_document(
        file_path, enable_layout_detection, enable_table_extraction, confidence_threshold
    )


def get_ml_capabilities_for_file(file_path: Union[str, Path]) -> Dict[str, bool]:
    """Get ML processing capabilities for a file type."""
    processor = UniversalMLProcessor()
    return processor.get_file_type_capabilities(file_path)
