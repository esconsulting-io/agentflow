from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from framework.logging.enhanced_logger import get_logger

if TYPE_CHECKING:
    from framework.llm.llm_protocol import LLMService

logger = get_logger()


class QueryProcessorResult(BaseModel):
    """Result from a query processor containing transformed queries and metadata."""

    queries: list[str] = Field(description="List of processed/generated queries")
    original_query: str = Field(description="The original input query")
    processor_type: str = Field(description="Type of processor that generated this result")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Additional metadata from processing")
    processing_time_ms: float | None = Field(default=None, description="Time taken to process in milliseconds")


class QueryProcessorConfig(BaseModel):
    """Configuration for query processors."""

    enabled: bool = Field(default=True, description="Whether this processor is enabled")
    parallel: bool = Field(
        default=False,
        description="Whether this processor can run in parallel with others",
    )
    priority: int = Field(default=100, description="Priority order (lower numbers run first)")
    config: dict[str, Any] = Field(default_factory=dict, description="Processor-specific configuration")


class BaseQueryProcessor(ABC):
    """
    Abstract base class for query processors.

    Query processors transform user queries in various ways to improve retrieval:
    - Multi-query generation (creating multiple query variants)
    - Query decomposition (breaking complex queries into sub-queries)
    - Query expansion (adding synonyms and related terms)
    - Step-back prompting (generating broader conceptual queries)
    """

    def __init__(
        self,
        config: QueryProcessorConfig | None = None,
        llm_service: "LLMService | None" = None,
    ):
        """
        Initialize the query processor with configuration.
        
        Args:
            config: Processor configuration
            llm_service: Optional LLM service. If None, will be fetched from ServiceRegistry on first use.
        """
        self.config = config or QueryProcessorConfig()
        self.processor_type = self.__class__.__name__
        self._llm_service = llm_service

        if self.config.enabled:
            logger.debug(f"Initialized {self.processor_type} with config: {self.config.config}")
        else:
            logger.debug(f"{self.processor_type} is disabled")

    def _get_llm_service(self) -> "LLMService":
        """
        Get the LLM service, initializing from ServiceRegistry if needed.
        
        Raises:
            QueryProcessorError: If LLM service is not available
        """
        if self._llm_service is None:
            try:
                from framework.llm.llm_protocol import LLMService
                from framework.services import ServiceRegistry
                
                self._llm_service = ServiceRegistry.get("llm_service", LLMService)
            except Exception as e:
                logger.error(f"Failed to get LLM service from registry: {e}")
                raise QueryProcessorError(
                    "LLM service not available", self.processor_type, "initialization"
                ) from e
        return self._llm_service

    @abstractmethod
    async def process_query(self, query: str, **kwargs) -> QueryProcessorResult:
        """
        Process a query and return transformed queries.

        Args:
            query: The original user query
            **kwargs: Additional processor-specific arguments

        Returns:
            QueryProcessorResult containing the processed queries and metadata
        """
        pass

    def is_enabled(self) -> bool:
        """Check if this processor is enabled."""
        return self.config.enabled

    def get_priority(self) -> int:
        """Get the priority order for this processor."""
        return self.config.priority

    def can_run_parallel(self) -> bool:
        """Check if this processor can run in parallel with others."""
        return self.config.parallel

    def get_config(self, key: str, default: Any = None) -> Any:
        """Get a configuration value for this processor."""
        return self.config.config.get(key, default)

    def __repr__(self) -> str:
        status = "enabled" if self.config.enabled else "disabled"
        return f"{self.processor_type}({status}, priority={self.config.priority})"


class QueryProcessorError(Exception):
    """Base exception for query processor errors."""

    def __init__(self, message: str, processor_type: str, original_query: str):
        self.processor_type = processor_type
        self.original_query = original_query
        super().__init__(f"{processor_type}: {message} (query: '{original_query}')")


class QueryProcessorTimeout(QueryProcessorError):
    """Exception raised when query processing times out."""

    pass


class QueryProcessorValidationError(QueryProcessorError):
    """Exception raised when query processing input validation fails."""

    pass
