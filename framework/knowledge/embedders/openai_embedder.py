import asyncio
from typing import List, Optional, Any
from openai import AsyncOpenAI
from framework.knowledge.base import BaseEmbedder
from framework.utils.timeout_utils import run_with_timeout
from framework.logging.enhanced_logger import get_logger
from config.settings import Settings

logger = get_logger()

class OpenAIEmbedder(BaseEmbedder):
    """
    An embedder that uses OpenAI's embedding models to create embeddings.
    
    Supports various OpenAI embedding models including:
    - text-embedding-3-small (recommended for most use cases)
    - text-embedding-3-large (highest quality)
    - text-embedding-ada-002 (legacy model)
    """
    
    # Available embedding models with their dimensions
    MODEL_DIMENSIONS = {
        "text-embedding-3-small": 1536,
        "text-embedding-3-large": 3072,
        "text-embedding-ada-002": 1536,
    }
    
    def __init__(
        self, 
        model: str = "text-embedding-3-small",
        api_key: Optional[str] = None,
        dimensions: Optional[int] = None,
        client: Optional[AsyncOpenAI] = None
    ):
        """
        Initialize the OpenAI embedder.
        
        Args:
            model: The OpenAI embedding model to use
            api_key: OpenAI API key (if not provided, will use env var OPENAI_API_KEY)
            dimensions: Optional dimension reduction for newer models
            client: Optional pre-configured AsyncOpenAI client
        """
        self.model = model
        self.dimensions = dimensions
        
        # Validate model
        if model not in self.MODEL_DIMENSIONS:
            logger.warning(f"Model {model} not in known models: {list(self.MODEL_DIMENSIONS.keys())}")
        
        # Validate dimensions for models that support it
        if dimensions and model in ["text-embedding-3-small", "text-embedding-3-large"]:
            max_dim = self.MODEL_DIMENSIONS[model]
            if dimensions > max_dim:
                raise ValueError(f"Dimensions {dimensions} exceed maximum {max_dim} for model {model}")
        
        # Initialize client
        if client:
            self.client = client
        else:
            # Get API key from parameter or settings
            if not api_key:
                settings = Settings()
                api_key = settings.OPENAI_API_KEY
                
            if not api_key:
                raise ValueError(
                    "OpenAI API key not provided. "
                    "Set OPENAI_API_KEY environment variable or pass api_key parameter."
                )
            
            self.client = AsyncOpenAI(api_key=api_key)
        
        logger.info(f"OpenAI embedder initialized with model: {model}")
        if dimensions:
            logger.info(f"Using custom dimensions: {dimensions}")

    async def _run_with_timeout(self, func, *args, **kwargs):
        """Helper to run an async function with timeout."""
        return await run_with_timeout(func, timeout_type='knowledge_embedding', *args, **kwargs)

    async def embed_documents(self, documents: List[str]) -> List[List[float]]:
        """
        Embeds a list of documents using the OpenAI embedding model.
        
        Args:
            documents: List of text documents to embed
            
        Returns:
            List of embeddings, one for each document
        """
        if not documents:
            return []
        
        try:
            # Prepare embedding parameters
            params = {
                "input": documents,
                "model": self.model,
            }
            
            # Add dimensions if specified (only for newer models)
            if self.dimensions and self.model in ["text-embedding-3-small", "text-embedding-3-large"]:
                params["dimensions"] = self.dimensions
            
            logger.debug(f"Embedding {len(documents)} documents with OpenAI model {self.model}")
            
            # Make API call with timeout
            response = await self._run_with_timeout(
                self.client.embeddings.create,
                **params
            )
            
            # Extract embeddings from response
            embeddings = [data.embedding for data in response.data]
            
            logger.debug(f"Successfully embedded {len(embeddings)} documents")
            return embeddings
            
        except Exception as e:
            logger.error(f"Failed to embed documents with OpenAI: {str(e)}")
            raise

    async def embed_query(self, query: str) -> List[float]:
        """
        Embeds a single query using the OpenAI embedding model.
        
        Args:
            query: Text query to embed
            
        Returns:
            Single embedding vector
        """
        if not query.strip():
            raise ValueError("Query cannot be empty")
        
        try:
            # Prepare embedding parameters
            params = {
                "input": [query],  # OpenAI API expects a list
                "model": self.model,
            }
            
            # Add dimensions if specified
            if self.dimensions and self.model in ["text-embedding-3-small", "text-embedding-3-large"]:
                params["dimensions"] = self.dimensions
            
            logger.debug(f"Embedding query with OpenAI model {self.model}")
            
            # Make API call with timeout
            response = await self._run_with_timeout(
                self.client.embeddings.create,
                **params
            )
            
            # Extract single embedding from response
            embedding = response.data[0].embedding
            
            logger.debug("Successfully embedded query")
            return embedding
            
        except Exception as e:
            logger.error(f"Failed to embed query with OpenAI: {str(e)}")
            raise

    def get_chroma_embedding_function(self) -> Optional[Any]:
        """
        Returns an embedding function compatible with ChromaDB.
        
        Returns:
            ChromaDB-compatible embedding function or None if not available
        """
        try:
            from chromadb.utils import embedding_functions
            
            # Create ChromaDB OpenAI embedding function
            # Note: ChromaDB's OpenAI function uses synchronous client
            embedding_func = embedding_functions.OpenAIEmbeddingFunction(
                api_key=self.client.api_key,
                model_name=self.model
            )
            
            # Add dimensions if specified and supported
            if (self.dimensions and 
                self.model in ["text-embedding-3-small", "text-embedding-3-large"] and
                hasattr(embedding_func, '_dimensions')):
                embedding_func._dimensions = self.dimensions
            
            return embedding_func
            
        except ImportError:
            logger.warning("ChromaDB not available, cannot create ChromaDB embedding function")
            return None
        except Exception as e:
            logger.warning(f"Failed to create ChromaDB embedding function: {str(e)}")
            return None

    def get_embedding_dimension(self) -> int:
        """
        Get the dimension of embeddings produced by this model.
        
        Returns:
            Embedding dimension
        """
        if self.dimensions:
            return self.dimensions
        return self.MODEL_DIMENSIONS.get(self.model, 1536)  # Default fallback

    def __repr__(self) -> str:
        dims = f", dimensions={self.dimensions}" if self.dimensions else ""
        return f"OpenAIEmbedder(model='{self.model}'{dims})"