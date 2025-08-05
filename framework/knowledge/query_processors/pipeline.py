import asyncio
import time
from typing import List, Dict, Any, Optional, Set
from framework.logging.enhanced_logger import get_logger
from .base import BaseQueryProcessor, QueryProcessorResult, QueryProcessorError

logger = get_logger()


class ModularQueryPipeline:
    """
    Pipeline for running multiple query processors in a modular, configurable way.
    
    This pipeline allows users to:
    - Enable/disable specific query processors
    - Run processors in sequence or parallel
    - Configure processor-specific settings
    - Combine results from multiple processors
    
    Example:
        pipeline = ModularQueryPipeline()
        pipeline.add_processor(MultiQueryProcessor())
        pipeline.add_processor(DecompositionProcessor())
        
        results = await pipeline.process("What is machine learning?")
    """
    
    def __init__(self, max_parallel_processors: int = 3):
        """
        Initialize the modular query pipeline.
        
        Args:
            max_parallel_processors: Maximum number of processors to run in parallel
        """
        self.processors: List[BaseQueryProcessor] = []
        self.max_parallel_processors = max_parallel_processors
        self._processor_names: Set[str] = set()
        
        logger.info(f"Initialized ModularQueryPipeline with max_parallel={max_parallel_processors}")
    
    def add_processor(self, processor: BaseQueryProcessor) -> None:
        """
        Add a query processor to the pipeline.
        
        Args:
            processor: The query processor to add
            
        Raises:
            ValueError: If a processor with the same type is already added
        """
        processor_name = processor.__class__.__name__
        
        if processor_name in self._processor_names:
            raise ValueError(f"Processor {processor_name} is already in the pipeline")
        
        self.processors.append(processor)
        self._processor_names.add(processor_name)
        
        logger.info(f"Added processor: {processor}")
    
    def remove_processor(self, processor_type: str) -> bool:
        """
        Remove a processor by type name.
        
        Args:
            processor_type: Name of the processor class to remove
            
        Returns:
            True if processor was removed, False if not found
        """
        for i, processor in enumerate(self.processors):
            if processor.__class__.__name__ == processor_type:
                removed_processor = self.processors.pop(i)
                self._processor_names.remove(processor_type)
                logger.info(f"Removed processor: {removed_processor}")
                return True
        
        logger.warning(f"Processor {processor_type} not found in pipeline")
        return False
    
    def get_enabled_processors(self) -> List[BaseQueryProcessor]:
        """Get list of enabled processors sorted by priority."""
        enabled = [p for p in self.processors if p.is_enabled()]
        return sorted(enabled, key=lambda p: p.get_priority())
    
    def get_parallel_processors(self) -> List[BaseQueryProcessor]:
        """Get list of enabled processors that can run in parallel."""
        enabled = self.get_enabled_processors()
        return [p for p in enabled if p.can_run_parallel()]
    
    def get_sequential_processors(self) -> List[BaseQueryProcessor]:
        """Get list of enabled processors that must run sequentially."""
        enabled = self.get_enabled_processors()
        return [p for p in enabled if not p.can_run_parallel()]
    
    async def process(self, 
                     query: str, 
                     processor_config: Optional[Dict[str, Dict[str, Any]]] = None,
                     **kwargs) -> List[QueryProcessorResult]:
        """
        Process a query through all enabled processors.
        
        Args:
            query: The user query to process
            processor_config: Optional per-processor configuration overrides
            **kwargs: Additional arguments passed to all processors
            
        Returns:
            List of QueryProcessorResult from all processors
        """
        start_time = time.time()
        
        if not query or not query.strip():
            raise ValueError("Query cannot be empty")
        
        processor_config = processor_config or {}
        
        # Get enabled processors
        parallel_processors = self.get_parallel_processors()
        sequential_processors = self.get_sequential_processors()
        
        if not parallel_processors and not sequential_processors:
            logger.warning("No enabled processors in pipeline")
            return []
        
        logger.debug(f"Processing query with {len(parallel_processors)} parallel and {len(sequential_processors)} sequential processors")
        
        results: List[QueryProcessorResult] = []
        
        try:
            # Run parallel processors
            if parallel_processors:
                parallel_results = await self._run_parallel_processors(
                    parallel_processors, query, processor_config, **kwargs
                )
                results.extend(parallel_results)
            
            # Run sequential processors
            if sequential_processors:
                sequential_results = await self._run_sequential_processors(
                    sequential_processors, query, processor_config, **kwargs
                )
                results.extend(sequential_results)
            
            processing_time = (time.time() - start_time) * 1000
            logger.debug(f"Pipeline processed query in {processing_time:.1f}ms with {len(results)} results")
            
            return results
            
        except Exception as e:
            processing_time = (time.time() - start_time) * 1000
            logger.error(f"Pipeline processing failed after {processing_time:.1f}ms: {str(e)}")
            raise
    
    async def _run_parallel_processors(self, 
                                     processors: List[BaseQueryProcessor],
                                     query: str,
                                     processor_config: Dict[str, Dict[str, Any]],
                                     **kwargs) -> List[QueryProcessorResult]:
        """Run processors in parallel with concurrency limit."""
        
        async def process_with_config(processor: BaseQueryProcessor) -> Optional[QueryProcessorResult]:
            processor_name = processor.__class__.__name__
            config_overrides = processor_config.get(processor_name, {})
            merged_kwargs = {**kwargs, **config_overrides}
            
            try:
                return await processor.process_query(query, **merged_kwargs)
            except Exception as e:
                logger.error(f"Processor {processor_name} failed: {str(e)}")
                return None
        
        # Limit concurrent processors
        semaphore = asyncio.Semaphore(self.max_parallel_processors)
        
        async def limited_process(processor: BaseQueryProcessor) -> Optional[QueryProcessorResult]:
            async with semaphore:
                return await process_with_config(processor)
        
        # Run all parallel processors
        tasks = [limited_process(processor) for processor in processors]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        
        # Filter out None results and exceptions
        valid_results = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.error(f"Parallel processor {processors[i].__class__.__name__} raised exception: {result}")
            elif result is not None:
                valid_results.append(result)
        
        return valid_results
    
    async def _run_sequential_processors(self,
                                       processors: List[BaseQueryProcessor],
                                       query: str,
                                       processor_config: Dict[str, Dict[str, Any]],
                                       **kwargs) -> List[QueryProcessorResult]:
        """Run processors sequentially in priority order."""
        results = []
        
        for processor in processors:
            processor_name = processor.__class__.__name__
            config_overrides = processor_config.get(processor_name, {})
            merged_kwargs = {**kwargs, **config_overrides}
            
            try:
                result = await processor.process_query(query, **merged_kwargs)
                if result:
                    results.append(result)
            except Exception as e:
                logger.error(f"Sequential processor {processor_name} failed: {str(e)}")
                # Continue with other processors
                continue
        
        return results
    
    def get_all_queries(self, results: List[QueryProcessorResult]) -> List[str]:
        """
        Extract all unique queries from processor results.
        
        Args:
            results: List of QueryProcessorResult from processors
            
        Returns:
            List of unique queries (preserves order)
        """
        seen = set()
        unique_queries = []
        
        for result in results:
            for query in result.queries:
                if query.lower() not in seen:
                    seen.add(query.lower())
                    unique_queries.append(query)
        
        return unique_queries
    
    def get_processor_summary(self) -> Dict[str, Any]:
        """Get a summary of all processors in the pipeline."""
        return {
            "total_processors": len(self.processors),
            "enabled_processors": len(self.get_enabled_processors()),
            "parallel_processors": len(self.get_parallel_processors()),
            "sequential_processors": len(self.get_sequential_processors()),
            "processors": [
                {
                    "name": p.__class__.__name__,
                    "enabled": p.is_enabled(),
                    "priority": p.get_priority(),
                    "parallel": p.can_run_parallel()
                }
                for p in self.processors
            ]
        }
    
    def __repr__(self) -> str:
        enabled_count = len(self.get_enabled_processors())
        total_count = len(self.processors)
        return f"ModularQueryPipeline({enabled_count}/{total_count} enabled processors)"