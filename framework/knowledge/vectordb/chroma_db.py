import chromadb
from chromadb.utils import embedding_functions
from typing import List, Tuple, Any, Dict, Optional, Literal
import uuid
import re
from rank_bm25 import BM25Okapi

from framework.knowledge.base import BaseVectorDB, Document, BaseEmbedder
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

class ChromaVectorDB(BaseVectorDB):
    """
    A vector database using ChromaDB for persistent storage and search.
    """
    def __init__(self, path: str, collection_name: str, embedder: BaseEmbedder):
        self.client = chromadb.PersistentClient(path=path)
        self.embedder = embedder  # Store for manual embedding calculations
        
        embedding_function = embedder.get_chroma_embedding_function()
        if embedding_function is None:
            raise ValueError("The provided embedder is not compatible with ChromaDB.")

        self.collection = self.client.get_or_create_collection(
            name=collection_name,
            embedding_function=embedding_function
        )
        
        # Add BM25 support for hybrid search
        self.bm25_index: Optional[BM25Okapi] = None
        self.bm25_corpus: List[List[str]] = []
        self.doc_content_map: Dict[str, str] = {}  # doc_id -> content mapping

    def _tokenize_text(self, text: str) -> List[str]:
        """
        Proper tokenization for BM25 that handles case, punctuation, and word boundaries.
        """
        # Convert to lowercase
        text = text.lower()
        # Remove punctuation and split on whitespace/punctuation
        tokens = re.findall(r'\b\w+\b', text)
        # Filter out very short tokens (optional)
        tokens = [token for token in tokens if len(token) > 1]
        return tokens

    async def add_documents(self, documents: List[Document], embeddings: List[List[float]]):
        """
        Adds documents to the Chroma collection.
        Now also builds BM25 index for hybrid search support.
        """
        if not documents:
            return

        # Add to ChromaDB collection
        self.collection.add(
            ids=[doc.id for doc in documents],
            documents=[doc.content for doc in documents],
            metadatas=[doc.metadata for doc in documents],
        )
        
        # Build BM25 index for keyword search
        for doc in documents:
            self.doc_content_map[doc.id] = doc.content
            tokenized_content = self._tokenize_text(doc.content)
            self.bm25_corpus.append(tokenized_content)
        
        # Rebuild BM25 index with updated corpus
        if self.bm25_corpus:
            self.bm25_index = BM25Okapi(self.bm25_corpus)

    async def search(
        self, query_embedding: List[float], top_k: int, threshold: float, query: Optional[str] = None, 
        search_type: Literal["semantic", "keyword", "hybrid"] = "semantic", context_window: int = 0, 
        metadata_filters: Optional[Dict] = None, **kwargs
    ) -> List[Tuple[Document, float]]:
        """
        Searches the collection using semantic, keyword, or hybrid search.
        Now properly uses pre-computed embeddings and supports all search types.
        """
        logger.debug(f"ChromaDB.search called with search_type='{search_type}', top_k={top_k}")
        
        final_results: List[Tuple[Document, float]] = []
        
        # Initialize result containers
        semantic_results = []
        bm25_results = []
        
        # Step 1: Semantic Search (for semantic and hybrid modes)
        if search_type in ["semantic", "hybrid"]:
            try:
                # Use pre-computed query embedding for semantic search
                query_params = {
                    "query_embeddings": [query_embedding],
                    "n_results": top_k * 2,  # Get more for potential hybrid fusion
                }
                
                # Add metadata filtering with improved support
                if metadata_filters:
                    chroma_filters = self._convert_metadata_filters(metadata_filters)
                    if chroma_filters:
                        query_params["where"] = chroma_filters

                results = self.collection.query(**query_params)

                if results and results["ids"]:
                    ids = results["ids"][0]
                    docs = results["documents"][0]
                    metadatas = results["metadatas"][0]
                    distances = results["distances"][0]

                    for i, doc_id in enumerate(ids):
                        similarity = 1.0 / (1.0 + distances[i])
                        if similarity >= threshold:
                            metadata = metadatas[i].copy() if metadatas[i] else {}
                            metadata['source'] = 'semantic'
                            doc = Document(id=doc_id, content=docs[i], metadata=metadata)
                            semantic_results.append((doc, similarity, doc_id))
                            
            except Exception as e:
                logger.warning(f"Semantic search failed: {e}")
        
        # Step 2: Keyword/BM25 Search (for keyword and hybrid modes)
        if search_type in ["keyword", "hybrid"] and query and self.bm25_index:
            try:
                tokenized_query = self._tokenize_text(query)
                bm25_scores = self.bm25_index.get_scores(tokenized_query)
                
                # Get document IDs in corpus order
                doc_ids = list(self.doc_content_map.keys())
                
                # Create BM25 results
                bm25_candidates = [(doc_ids[i], score) for i, score in enumerate(bm25_scores)]
                bm25_candidates.sort(key=lambda x: x[1], reverse=True)
                bm25_candidates = bm25_candidates[:top_k]
                
                # Convert to Document objects
                for doc_id, score in bm25_candidates:
                    if doc_id in self.doc_content_map:
                        # Get full document from ChromaDB to preserve metadata
                        chroma_result = self.collection.get(ids=[doc_id])
                        if chroma_result["ids"]:
                            content = chroma_result["documents"][0]
                            metadata = chroma_result["metadatas"][0] or {}
                            
                            # Apply metadata filtering
                            if not metadata_filters or self._matches_metadata_filters(metadata, metadata_filters):
                                metadata['source'] = 'keyword'
                                metadata['bm25_score'] = score
                                # Normalize BM25 score to 0-1 range
                                normalized_score = min(score / 10.0, 1.0)
                                doc = Document(id=doc_id, content=content, metadata=metadata)
                                bm25_results.append((doc, normalized_score, doc_id))
                                
            except Exception as e:
                logger.warning(f"BM25 search failed: {e}")
        
        # Step 3: Combine results based on search type
        if search_type == "semantic":
            final_results = [(doc, score) for doc, score, _ in semantic_results]
        elif search_type == "keyword":
            final_results = [(doc, score) for doc, score, _ in bm25_results]
        else:  # hybrid - combine both with RRF-like scoring
            # Simple combination: merge and deduplicate by document ID
            combined_docs = {}
            
            # Add semantic results
            for doc, score, doc_id in semantic_results:
                combined_docs[doc_id] = (doc, score, 'semantic')
            
            # Add/update with BM25 results
            for doc, score, doc_id in bm25_results:
                if doc_id in combined_docs:
                    # Document found by both methods
                    existing_doc, existing_score, _ = combined_docs[doc_id]
                    # Use higher score and mark as 'both'
                    combined_score = max(existing_score, score)
                    existing_doc.metadata['source'] = 'both'
                    existing_doc.metadata['bm25_score'] = score
                    combined_docs[doc_id] = (existing_doc, combined_score, 'both')
                else:
                    # Document only found by BM25
                    combined_docs[doc_id] = (doc, score, 'keyword')
            
            final_results = [(doc, score) for doc, score, _ in combined_docs.values()]
        
        # Sort by score and limit results
        final_results.sort(key=lambda x: x[1], reverse=True)
        final_results = final_results[:top_k]
        
        logger.debug(f"ChromaDB search returned {len(final_results)} results")
        return final_results

    def _convert_metadata_filters(self, filters: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        Convert FAISS-style metadata filters to ChromaDB format.
        ChromaDB has more limited filter support than FAISS.
        """
        if not filters:
            return None
        
        chroma_filters = {}
        
        for key, value in filters.items():
            # Handle simple cases that ChromaDB supports
            if isinstance(value, (str, int, float, bool)):
                chroma_filters[key] = {"$eq": value}
            elif isinstance(value, list):
                chroma_filters[key] = {"$in": value}
            elif isinstance(value, dict):
                # Handle range queries (limited support)
                if "$eq" in value:
                    chroma_filters[key] = {"$eq": value["$eq"]}
                elif "$ne" in value:
                    chroma_filters[key] = {"$ne": value["$ne"]}
                # Note: ChromaDB has limited range query support
        
        return chroma_filters if chroma_filters else None

    def _matches_metadata_filters(self, metadata: Dict[str, Any], filters: Dict[str, Any]) -> bool:
        """
        Check if document metadata matches filters (fallback for complex filters).
        Uses the same logic as FAISS for consistency.
        """
        for filter_key, filter_value in filters.items():
            # Handle nested keys (e.g., "key.subkey")
            if "." in filter_key:
                keys = filter_key.split(".")
                current_value = metadata
                for key in keys:
                    if isinstance(current_value, dict) and key in current_value:
                        current_value = current_value[key]
                    else:
                        return False
                doc_value = current_value
            else:
                # Simple key lookup
                if filter_key not in metadata:
                    return False
                doc_value = metadata[filter_key]
            
            # Apply filter logic
            if isinstance(filter_value, list):
                # List membership check
                if doc_value not in filter_value:
                    return False
            elif isinstance(filter_value, dict):
                # Range queries
                if "$gte" in filter_value and doc_value < filter_value["$gte"]:
                    return False
                if "$lte" in filter_value and doc_value > filter_value["$lte"]:
                    return False
                if "$gt" in filter_value and doc_value <= filter_value["$gt"]:
                    return False
                if "$lt" in filter_value and doc_value >= filter_value["$lt"]:
                    return False
                if "$eq" in filter_value and doc_value != filter_value["$eq"]:
                    return False
                if "$ne" in filter_value and doc_value == filter_value["$ne"]:
                    return False
            else:
                # Exact match
                if doc_value != filter_value:
                    return False
        
        return True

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