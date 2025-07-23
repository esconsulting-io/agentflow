import chromadb
from chromadb.utils import embedding_functions
from typing import List, Tuple, Any, Dict, Optional
import uuid

from framework.knowledge.base import BaseVectorDB, Document, BaseEmbedder

class ChromaVectorDB(BaseVectorDB):
    """
    A vector database using ChromaDB for persistent storage and search.
    """
    def __init__(self, path: str, collection_name: str, embedder: BaseEmbedder):
        self.client = chromadb.PersistentClient(path=path)
        
        embedding_function = embedder.get_chroma_embedding_function()
        if embedding_function is None:
            raise ValueError("The provided embedder is not compatible with ChromaDB.")

        self.collection = self.client.get_or_create_collection(
            name=collection_name,
            embedding_function=embedding_function
        )

    async def add_documents(self, documents: List[Document], embeddings: List[List[float]]):
        """
        Adds documents to the Chroma collection.
        Chroma handles embeddings internally if an embedding function is provided,
        so the `embeddings` parameter is ignored.
        """
        if not documents:
            return

        self.collection.add(
            ids=[doc.id for doc in documents],
            documents=[doc.content for doc in documents],
            metadatas=[doc.metadata for doc in documents],
        )

    async def search(
        self, query_embedding: List[float], top_k: int, threshold: float, query: Optional[str] = None, metadata_filters: Optional[Dict] = None, **kwargs
    ) -> List[Tuple[Document, float]]:
        """
        Searches the collection for a query.
        The `query_embedding` is ignored as Chroma calculates it.
        """
        if not query:
            raise ValueError("ChromaDB search requires the raw 'query' text.")

        # Build ChromaDB query parameters
        query_params = {
            "query_texts": [query],
            "n_results": top_k,
        }
        
        # Add metadata filtering if provided
        if metadata_filters:
            query_params["where"] = metadata_filters

        results = self.collection.query(**query_params)

        final_results: List[Tuple[Document, float]] = []
        if results and results["ids"]:
            ids = results["ids"][0]
            docs = results["documents"][0]
            metadatas = results["metadatas"][0]
            distances = results["distances"][0]

            for i, doc_id in enumerate(ids):
                similarity = 1.0 / (1.0 + distances[i])
                if similarity >= threshold:
                    # Add consistent metadata fields like FAISS does
                    metadata = metadatas[i].copy() if metadatas[i] else {}
                    metadata['source'] = 'semantic'  # ChromaDB only does semantic search
                    
                    doc = Document(id=doc_id, content=docs[i], metadata=metadata)
                    final_results.append((doc, similarity))
        
        return final_results

    async def save(self, path: str):
        # ChromaDB with PersistentClient saves automatically.
        pass

    async def load(self, path: str):
        # ChromaDB with PersistentClient loads automatically.
        pass

    def index_exists(self, path: str) -> bool:
        # Difficult to check for a collection's existence without trying to get it.
        # For this implementation, we assume if the path exists, it's usable.
        import os
        return os.path.exists(path) 