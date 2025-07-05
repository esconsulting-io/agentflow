import os
import pickle
import numpy as np
import faiss
from typing import List, Dict, Tuple, Any, Literal, Optional
from rank_bm25 import BM25Okapi

from framework.agents.capabilities.knowledge.base import BaseVectorDB, Document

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

    def _get_paths(self, path: str) -> Tuple[str, str, str]:
        """Helper to get standardized file paths for index and doc map."""
        base_path = path
        index_path = f"{base_path}.faiss"
        doc_map_path = f"{base_path}.pkl"
        bm25_path = f"{base_path}.bm25"
        return index_path, doc_map_path, bm25_path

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
        self.index.add_with_ids(embedding_array, ids)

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

        # --- BM25 Indexing ---
        # Rebuild from the entire doc_map to ensure it's always complete
        all_docs_content = [doc.content for doc in self.doc_map.values()]
        tokenized_corpus = [doc.split(" ") for doc in all_docs_content]
        if tokenized_corpus:
            self.bm25_index = BM25Okapi(tokenized_corpus)

    async def search(
        self, query_embedding: List[float], top_k: int, threshold: float, query: Optional[str] = None,
        search_type: Literal["semantic", "hybrid"] = "semantic", context_window: int = 0, metadata_filters: Optional[Dict] = None
    ) -> List[Tuple[Document, float]]:
        if self.index is None: return []

        print(f"\n[DEBUG] FaissVectorDB.search called with query: '{query[:50]}...'")
        print(f"[DEBUG] Search params: top_k={top_k}, threshold={threshold}, search_type='{search_type}'")
        if metadata_filters:
            print(f"[DEBUG] Metadata filters: {metadata_filters}")

        # Step 1: Semantic Search
        query_array = np.array([query_embedding], dtype=np.float32)
        distances, ids = self.index.search(query_array, top_k) 
        
        print(f"[DEBUG] Raw FAISS search returned {len(ids[0])} results. Scores before thresholding:")
        semantic_results: Dict[int, float] = {}
        for id_, dist in zip(ids[0], distances[0]):
            if id_ != -1:
                score = 1.0 / (1.0 + np.sqrt(dist))
                semantic_results[int(id_)] = score
                doc_content = self.doc_map.get(int(id_), "DOC NOT FOUND").content[:80].replace('\n', ' ')
                print(f"  - ID: {id_}, Score: {score:.4f}, Content: '{doc_content}...'")

        # Filter by threshold *after* logging
        filtered_semantic_results = {id_: s for id_, s in semantic_results.items() if s >= threshold}
        print(f"[DEBUG] Found {len(filtered_semantic_results)} semantic results >= threshold {threshold}")

        # Step 2 & 3: Hybrid Search (if applicable)
        if search_type == "hybrid" and query and self.bm25_index:
            # Get BM25 scores for all documents
            tokenized_query = query.split(" ")
            bm25_scores = self.bm25_index.get_scores(tokenized_query)
            
            # Get top_k BM25 results
            doc_ids = list(self.doc_map.keys())
            bm25_results = [(doc_ids[i], score) for i, score in enumerate(bm25_scores)]
            bm25_results.sort(key=lambda x: x[1], reverse=True)
            bm25_results = bm25_results[:top_k]
            
            # Combine results from both methods
            primary_doc_ids = set()
            # Add semantic results
            for doc_id in filtered_semantic_results:
                primary_doc_ids.add(doc_id)
            # Add BM25 results
            for doc_id, _ in bm25_results:
                primary_doc_ids.add(doc_id)
            
            print(f"[DEBUG] Hybrid search combined {len(filtered_semantic_results)} semantic results with {len(bm25_results)} BM25 results")
        else:
            primary_doc_ids = set(filtered_semantic_results.keys())

        # Step 3.5: Apply metadata filtering
        if metadata_filters:
            filtered_doc_ids = set()
            for doc_id in primary_doc_ids:
                doc = self.doc_map.get(doc_id)
                if doc and self._matches_metadata_filters(doc.metadata, metadata_filters):
                    filtered_doc_ids.add(doc_id)
            primary_doc_ids = filtered_doc_ids
            print(f"[DEBUG] After metadata filtering: {len(primary_doc_ids)} documents remain")

        print(f"[DEBUG] Total unique documents after combining methods: {len(primary_doc_ids)}")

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

        # Step 5: Build final results with proper score mapping
        final_results = []
        for doc_id in final_doc_ids:
            if doc_id in self.doc_map:
                doc = self.doc_map[doc_id]
                score = semantic_results.get(doc_id, 0.0)
                final_results.append((doc, score))
        
        # Sort by score (descending) then by source file and chunk number
        final_results.sort(key=lambda x: (-x[1], x[0].metadata.get("source_file", ""), x[0].metadata.get("chunk_number", 0)))
        
        print(f"[DEBUG] Returning {len(final_results)} total documents after context expansion.")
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
                pickle.dump(self.bm25_index, f)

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
                self.bm25_index = pickle.load(f)

    def index_exists(self, path: str) -> bool:
        index_path, doc_map_path, bm25_path = self._get_paths(path)
        # BM25 index is optional for backward compatibility
        return os.path.exists(index_path) and os.path.exists(doc_map_path) 