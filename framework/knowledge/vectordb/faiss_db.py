import os
import pickle
import numpy as np
import faiss
import re
from typing import List, Dict, Tuple, Any, Literal, Optional
from rank_bm25 import BM25Okapi

from framework.knowledge.base import BaseVectorDB, Document
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

class FaissVectorDB(BaseVectorDB):
    """
    A vector database using FAISS for efficient similarity search.
    It stores the FAISS index and a mapping from index IDs to Document objects.
    """

    def __init__(self):
        self.index: Optional[faiss.IndexIDMap] = None
        self.doc_map: Dict[int, Document] = {}
        self.source_doc_map: Dict[str, List[Document]] = {}
        self.bm25_index: Optional[BM25Okapi] = None
        self.bm25_corpus: List[List[str]] = []  # Store tokenized corpus for incremental updates

    def _get_paths(self, path: str) -> Tuple[str, str, str]:
        """Helper to get standardized file paths for index and doc map."""
        base_path = path
        index_path = f"{base_path}.faiss"
        doc_map_path = f"{base_path}.pkl"
        bm25_path = f"{base_path}.bm25"
        return index_path, doc_map_path, bm25_path
    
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
        if not documents:
            return

        if len(documents) != len(embeddings):
            raise ValueError("Number of documents and embeddings must be the same.")

        embedding_dim = len(embeddings[0])
        if self.index is None:
            # Initialize FAISS index
            self.index = faiss.IndexIDMap(faiss.IndexFlatL2(embedding_dim))

        # Prepare embeddings and IDs for FAISS
        embedding_array = np.array(embeddings, dtype=np.float32)
        
        # Create a contiguous range of new IDs.
        start_id = len(self.doc_map)
        ids = np.arange(start_id, start_id + len(documents))

        # Add to FAISS index
        self.index.add_with_ids(embedding_array, ids)  # type: ignore

        # Update the document map
        for i, doc in enumerate(documents):
            doc_id = start_id + i
            self.doc_map[doc_id] = doc
            source_file = doc.metadata.get("source_file")
            if source_file:
                if source_file not in self.source_doc_map:
                    self.source_doc_map[source_file] = []
                self.source_doc_map[source_file].append(doc)

        for source_file in self.source_doc_map:
            self.source_doc_map[source_file].sort(key=lambda d: d.metadata.get("chunk_number", 0))

        # --- BM25 Incremental Indexing ---
        # Add new documents to existing BM25 corpus instead of rebuilding
        new_tokenized_docs = [self._tokenize_text(doc.content) for doc in documents]
        
        if self.bm25_index is None:
            # First time: build initial index
            self.bm25_corpus = new_tokenized_docs
            self.bm25_index = BM25Okapi(self.bm25_corpus)
        else:
            # Incremental update: extend corpus and rebuild index
            # Note: BM25Okapi doesn't support true incremental updates,
            # but we minimize work by only rebuilding when necessary
            self.bm25_corpus.extend(new_tokenized_docs)
            self.bm25_index = BM25Okapi(self.bm25_corpus)

    async def search(
        self, query_embedding: List[float], top_k: int, threshold: float, query: Optional[str] = None,
        search_type: Literal["semantic", "keyword", "hybrid"] = "semantic", context_window: int = 0, metadata_filters: Optional[Dict] = None
    ) -> List[Tuple[Document, float]]:
        if self.index is None: return []

        logger.debug(f"FaissVectorDB.search called with query: '{query[:50] if query else 'None'}...'")
        logger.debug(f"Search params: top_k={top_k}, threshold={threshold}, search_type='{search_type}'")
        if metadata_filters:
            logger.debug(f"Metadata filters: {metadata_filters}")

        # Initialize result containers
        semantic_results: Dict[int, float] = {}
        bm25_results = []
        
        # Step 1: Semantic Search (for semantic and hybrid modes)
        if search_type in ["semantic", "hybrid"]:
            query_array = np.array([query_embedding], dtype=np.float32)
            distances, ids = self.index.search(query_array, top_k)  # type: ignore 
            
            for id_, dist in zip(ids[0], distances[0]):
                if id_ != -1:
                    score = 1.0 / (1.0 + np.sqrt(dist))
                    semantic_results[int(id_)] = score

            # Filter by threshold
            semantic_results = {id_: s for id_, s in semantic_results.items() if s >= threshold}

        # Step 2: Keyword/BM25 Search (for keyword and hybrid modes)
        if search_type in ["keyword", "hybrid"] and query and self.bm25_index:
            # Get BM25 scores for all documents using proper tokenization
            tokenized_query = self._tokenize_text(query)
            bm25_scores = self.bm25_index.get_scores(tokenized_query)
            
            # Get top_k BM25 results
            doc_ids = list(self.doc_map.keys())
            bm25_results = [(doc_ids[i], score) for i, score in enumerate(bm25_scores)]
            bm25_results.sort(key=lambda x: x[1], reverse=True)
            bm25_results = bm25_results[:top_k]
        
        # Step 3: Combine results based on search type
        if search_type == "semantic":
            primary_doc_ids = set(semantic_results.keys())
        elif search_type == "keyword":
            primary_doc_ids = set(doc_id for doc_id, _ in bm25_results)
        else:  # hybrid
            primary_doc_ids = set()
            # Add semantic results
            for doc_id in semantic_results:
                primary_doc_ids.add(doc_id)
            # Add BM25 results (NOT filtered by similarity threshold)
            for doc_id, _ in bm25_results:
                primary_doc_ids.add(doc_id)

        # Step 3.5: Apply metadata filtering
        if metadata_filters:
            filtered_doc_ids = set()
            for doc_id in primary_doc_ids:
                doc = self.doc_map.get(doc_id)
                if doc and self._matches_metadata_filters(doc.metadata, metadata_filters):
                    filtered_doc_ids.add(doc_id)
            primary_doc_ids = filtered_doc_ids




        # Step 4: Expand Context
        final_doc_ids: set[int] = set()
        for doc_id in primary_doc_ids:
            primary_doc = self.doc_map.get(doc_id)
            if not primary_doc: continue
            
            if context_window > 0:
                source_file = primary_doc.metadata.get("source_file")
                if source_file and source_file in self.source_doc_map:
                    source_chunks = self.source_doc_map[source_file]
                    primary_index = next((i for i, doc in enumerate(source_chunks) if doc.id == primary_doc.id), -1)
                    if primary_index != -1:
                        start = max(0, primary_index - context_window)
                        end = min(len(source_chunks), primary_index + context_window + 1)
                        for i in range(start, end):
                            neighbor_id = next((main_id for main_id, main_doc in self.doc_map.items() if main_doc.id == source_chunks[i].id), None)
                            if neighbor_id is not None: final_doc_ids.add(neighbor_id)
            else:
                final_doc_ids.add(doc_id)

        # Step 5: Build final results with proper score mapping and search type tracking
        final_results = []
        
        # Create BM25 score lookup for efficient access
        bm25_score_map = {doc_id: score for doc_id, score in bm25_results}
        
        for doc_id in final_doc_ids:
            if doc_id in self.doc_map:
                doc = self.doc_map[doc_id]
                
                # Add metadata about which search method found this result
                metadata = doc.metadata.copy()
                
                if search_type == "semantic":
                    # Pure semantic search
                    metadata['source'] = 'semantic'
                    score = semantic_results.get(doc_id, 0.0)
                elif search_type == "keyword":
                    # Pure keyword search
                    metadata['source'] = 'keyword'
                    raw_bm25_score = bm25_score_map.get(doc_id, 0.0)
                    metadata['bm25_score'] = raw_bm25_score
                    # Normalize BM25 score to 0-1 range for consistency
                    score = min(raw_bm25_score / 10.0, 1.0)  # Simple normalization
                else:  # hybrid search
                    # Determine if this was found by semantic search, BM25, or both
                    found_by_semantic = doc_id in semantic_results
                    found_by_bm25 = doc_id in bm25_score_map
                    
                    if found_by_semantic and found_by_bm25:
                        metadata['source'] = 'both'
                        # Use semantic score for consistency, but store BM25 score too
                        score = semantic_results.get(doc_id, 0.0)
                        metadata['bm25_score'] = bm25_score_map[doc_id]
                    elif found_by_semantic:
                        metadata['source'] = 'semantic'
                        score = semantic_results.get(doc_id, 0.0)
                    elif found_by_bm25:
                        metadata['source'] = 'keyword'
                        # Use normalized BM25 score for keyword-only results
                        raw_bm25_score = bm25_score_map[doc_id]
                        metadata['bm25_score'] = raw_bm25_score
                        # Normalize BM25 score to 0-1 range for consistency with semantic scores
                        score = min(raw_bm25_score / 10.0, 1.0)  # Simple normalization
                    else:
                        # For neighboring chunks, inherit from the primary search result
                        metadata['source'] = 'context'
                        score = 0.5  # Default score for context chunks
                
                # Create a new document with updated metadata
                updated_doc = Document(
                    id=doc.id,
                    content=doc.content,
                    metadata=metadata
                )
                final_results.append((updated_doc, score))
        
        # Sort by score (descending) then by source file and chunk number
        final_results.sort(key=lambda x: (-x[1], x[0].metadata.get("source_file", ""), x[0].metadata.get("chunk_number", 0)))
        

        return final_results

    def _matches_metadata_filters(self, metadata: Dict[str, Any], filters: Dict[str, Any]) -> bool:
        """
        Check if document metadata matches the provided filters.
        
        Supports:
        - Exact match: {"key": "value"}
        - List membership: {"key": ["value1", "value2"]}
        - Range queries: {"key": {"$gte": 10, "$lte": 20}}
        - Nested filters: {"key.subkey": "value"}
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
        if self.index is None:
            return
        
        index_path, doc_map_path, bm25_path = self._get_paths(path)
        os.makedirs(os.path.dirname(index_path), exist_ok=True)

        faiss.write_index(self.index, index_path)
        with open(doc_map_path, "wb") as f:
            pickle.dump({"doc_map": self.doc_map, "source_doc_map": self.source_doc_map}, f)
        if self.bm25_index:
            with open(bm25_path, "wb") as f:
                pickle.dump({"bm25_index": self.bm25_index, "bm25_corpus": self.bm25_corpus}, f)

    async def load(self, path: str):
        index_path, doc_map_path, bm25_path = self._get_paths(path)

        if not os.path.exists(index_path) or not os.path.exists(doc_map_path):
            raise FileNotFoundError("FAISS index or document map not found at the specified path.")

        self.index = faiss.read_index(index_path)
        with open(doc_map_path, "rb") as f:
            data = pickle.load(f)
            self.doc_map = data["doc_map"]
            self.source_doc_map = data.get("source_doc_map", {}) # Handle legacy cache
        if os.path.exists(bm25_path):
            with open(bm25_path, "rb") as f:
                bm25_data = pickle.load(f)
                # Handle both old format (just BM25 index) and new format (index + corpus)
                if isinstance(bm25_data, dict):
                    self.bm25_index = bm25_data.get("bm25_index")
                    self.bm25_corpus = bm25_data.get("bm25_corpus", [])
                else:
                    # Legacy format: just the BM25 index
                    self.bm25_index = bm25_data
                    self.bm25_corpus = []

    def index_exists(self, path: str) -> bool:
        index_path, doc_map_path, bm25_path = self._get_paths(path)
        # BM25 index is optional for backward compatibility
        return os.path.exists(index_path) and os.path.exists(doc_map_path) 