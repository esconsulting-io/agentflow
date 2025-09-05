import time
import asyncio
from typing import List, Optional
from framework.llm.llm_service import LLMService
from framework.services.service_registry import ServiceRegistry
from framework.utils.timeout_utils import run_with_timeout, get_timeout
from framework.logging.enhanced_logger import get_logger
from .base import BaseQueryProcessor, QueryProcessorResult, QueryProcessorConfig, QueryProcessorError

logger = get_logger()


class MultiQueryProcessor(BaseQueryProcessor):
    """
    Multi-Query processor that generates multiple query variants for improved retrieval.
    
    Based on LangChain's MultiQueryRetriever approach, this processor:
    1. Takes a user query and generates 3-5 alternative phrasings
    2. Helps overcome limitations of distance-based similarity search
    3. Provides different perspectives on the same information need
    
    Example:
        Input: "What is machine learning?"
        Output: [
            "What is machine learning?",
            "How does machine learning work?", 
            "Explain machine learning concepts",
            "Define artificial intelligence and ML",
            "What are machine learning algorithms?"
        ]
    """
    
    # Default prompt template enforcing strict, newline-only outputs
    DEFAULT_PROMPT_TEMPLATE = """You are a retrieval assistant. Generate {num_queries} diverse alternative queries for the user's question to improve recall.

Rules:
- Return EXACTLY {num_queries} lines
- Each line is ONE alternative query
- NO numbering, NO bullets, NO explanations
- Do NOT repeat the original wording verbatim

Original question:
{question}

Output (newline-separated, exactly {num_queries} lines):"""

    def __init__(self, 
                 llm_service: Optional[LLMService] = None,
                 config: Optional[QueryProcessorConfig] = None):
        """
        Initialize the Multi-Query processor.
        
        Args:
            llm_service: LLM service for generating query variants. If None, will get from ServiceRegistry.
            config: Configuration for the processor
        """
        # Set default configuration
        default_config = QueryProcessorConfig(
            enabled=True,
            parallel=True,  # Can run in parallel with other processors
            priority=50,    # Medium priority
            config={
                "num_queries": 5,
                "include_original": True,
                "model": "gpt-4o-mini",
                "temperature": 0.3,
                "max_tokens": 200,
                "prompt_template": self.DEFAULT_PROMPT_TEMPLATE
            }
        )
        
        # Merge with provided config
        if config:
            default_config.enabled = config.enabled
            default_config.parallel = config.parallel
            default_config.priority = config.priority
            default_config.config.update(config.config)
        
        super().__init__(default_config)
        
        # Initialize LLM service
        self.llm_service = llm_service
        if not self.llm_service:
            try:
                self.llm_service = ServiceRegistry.get('llm_service', LLMService)
            except Exception as e:
                logger.error(f"Failed to get LLM service from registry: {e}")
                raise QueryProcessorError(
                    "LLM service not available", 
                    self.processor_type, 
                    "initialization"
                )
    
    async def process_query(self, query: str, **kwargs) -> QueryProcessorResult:
        """
        Generate multiple query variants using LLM.
        
        Args:
            query: The original user query
            **kwargs: Additional arguments (can override config values)
            
        Returns:
            QueryProcessorResult with generated query variants
        """
        start_time = time.time()
        
        try:
            # Validate input
            if not query or not query.strip():
                raise QueryProcessorError(
                    "Query cannot be empty", 
                    self.processor_type, 
                    query
                )
            
            # Get configuration (kwargs can override config)
            num_queries = kwargs.get('num_queries', self.get_config('num_queries', 3))
            include_original = kwargs.get('include_original', self.get_config('include_original', True))
            model = kwargs.get('model', self.get_config('model', 'gpt-4o-mini'))
            temperature = kwargs.get('temperature', self.get_config('temperature', 0.3))
            max_tokens = kwargs.get('max_tokens', self.get_config('max_tokens', 200))
            prompt_template = kwargs.get('prompt_template', self.get_config('prompt_template', self.DEFAULT_PROMPT_TEMPLATE))
            
            logger.debug(f"Generating {num_queries} query variants for: '{query}'")
            
            # Prepare the prompt
            prompt = prompt_template.format(
                num_queries=num_queries,
                question=query
            )
            
            # Generate query variants using LLM
            # Use asyncio.wait_for to properly await the async coroutine with timeout
            completion = await asyncio.wait_for(
                self.llm_service.create_chat_completion(
                    messages=[{"role": "user", "content": prompt}],
                    model=model,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    stream=False
                ),
                timeout=get_timeout('knowledge_embedding')
            )
            
            # Parse the response
            if not completion or not hasattr(completion, 'choices') or not completion.choices:
                raise QueryProcessorError(
                    "LLM returned invalid response", 
                    self.processor_type, 
                    query
                )
            
            response_text = completion.choices[0].message.content.strip()
            
            # Split into individual queries and clean them
            generated_queries = []
            for line in response_text.split('\n'):
                cleaned_query = line.strip()
                # Remove numbering (e.g., "1. ", "- ", etc.)
                if cleaned_query and cleaned_query[0].isdigit():
                    cleaned_query = cleaned_query.split('.', 1)[-1].strip()
                if cleaned_query.startswith('- '):
                    cleaned_query = cleaned_query[2:].strip()
                
                if cleaned_query and cleaned_query != query:
                    generated_queries.append(cleaned_query)
            
            # Limit to requested number of queries
            generated_queries = generated_queries[:num_queries]
            
            # Include original query if requested
            all_queries = []
            if include_original:
                all_queries.append(query)
            all_queries.extend(generated_queries)
            
            # Remove duplicates while preserving order
            seen = set()
            unique_queries = []
            for q in all_queries:
                if q.lower() not in seen:
                    seen.add(q.lower())
                    unique_queries.append(q)
            
            processing_time = (time.time() - start_time) * 1000
            
            logger.debug(f"Generated {len(unique_queries)} unique query variants in {processing_time:.1f}ms")
            
            return QueryProcessorResult(
                queries=unique_queries,
                original_query=query,
                processor_type=self.processor_type,
                processing_time_ms=processing_time,
                metadata={
                    "num_requested": num_queries,
                    "num_generated": len(generated_queries),
                    "num_unique": len(unique_queries),
                    "include_original": include_original,
                    "model": model,
                    "temperature": temperature
                }
            )
            
        except Exception as e:
            processing_time = (time.time() - start_time) * 1000
            
            if isinstance(e, QueryProcessorError):
                raise
            
            logger.error(f"Multi-query processing failed: {str(e)}")
            raise QueryProcessorError(
                f"Failed to generate query variants: {str(e)}", 
                self.processor_type, 
                query
            )
    
    def validate_config(self) -> bool:
        """Validate the processor configuration."""
        try:
            num_queries = self.get_config('num_queries', 3)
            if not isinstance(num_queries, int) or num_queries < 1 or num_queries > 10:
                logger.warning(f"Invalid num_queries: {num_queries}. Should be 1-10.")
                return False
            
            temperature = self.get_config('temperature', 0.3)
            if not isinstance(temperature, (int, float)) or temperature < 0 or temperature > 1:
                logger.warning(f"Invalid temperature: {temperature}. Should be 0-1.")
                return False
            
            return True
            
        except Exception as e:
            logger.error(f"Config validation failed: {e}")
            return False
    
    def __repr__(self) -> str:
        num_queries = self.get_config('num_queries', 3)
        include_original = self.get_config('include_original', True)
        status = "enabled" if self.config.enabled else "disabled"
        return f"MultiQueryProcessor({status}, queries={num_queries}, include_original={include_original})"