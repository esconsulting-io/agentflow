from abc import ABC, abstractmethod
from typing import AsyncGenerator, List, Dict, Any, Tuple, Optional
from pydantic import BaseModel

class Document(BaseModel):
    id: str
    content: str
    metadata: Dict[str, Any]

class BaseKnowledgeSource(ABC):
    @abstractmethod
    async def load(self) -> AsyncGenerator[Document, None]:
        pass

class BaseEmbedder(ABC):
    @abstractmethod
    async def embed_documents(self, documents: List[str]) -> List[List[float]]:
        pass

    @abstractmethod
    async def embed_query(self, query: str) -> List[float]:
        pass

    def get_chroma_embedding_function(self) -> Optional[Any]:
        """
        Returns an embedding function compatible with ChromaDB, if applicable.
        """
        return None

class BaseVectorDB(ABC):
    @abstractmethod
    async def add_documents(self, documents: List[Document], embeddings: List[List[float]]):
        pass

    @abstractmethod
    async def search(
        self, query_embedding: List[float], top_k: int, threshold: float, query: Optional[str] = None, **kwargs
    ) -> List[Tuple[Document, float]]:
        pass

    @abstractmethod
    async def save(self, path: str):
        pass

    @abstractmethod
    async def load(self, path: str):
        pass

    @abstractmethod
    def index_exists(self, path: str) -> bool:
        pass

class BaseReranker(ABC):
    @abstractmethod
    async def rerank(self, query: str, documents: List[Document]) -> List[Document]:
        pass

class BaseQueryRewriter(ABC):
    @abstractmethod
    async def rewrite(self, query: str, history: Optional[List[Dict[str, Any]]] = None) -> str:
        pass 