"""
Result fusion strategies for combining search results from multiple sources.

This module provides different strategies for fusing results from semantic and
keyword search, including Reciprocal Rank Fusion (RRF).
"""

from abc import ABC, abstractmethod
from typing import List, Dict, Tuple, Any, Optional
import logging
from collections import defaultdict

from framework.knowledge.base import Document
from framework.knowledge.search_config import get_fusion_config, normalize_bm25_score

logger = logging.getLogger(__name__)


class ResultFusionStrategy(ABC):
    """Abstract base class for result fusion strategies."""
    
    @abstractmethod
    def fuse(self, 
             semantic_results: List[Tuple[Document, float]], 
             keyword_results: List[Tuple[Document, float]],
             **kwargs) -> List[Tuple[Document, float]]:
        """
        Fuse semantic and keyword search results.
        
        Args:
            semantic_results: List of (document, score) tuples from semantic search
            keyword_results: List of (document, score) tuples from keyword search
            **kwargs: Additional fusion parameters
            
        Returns:
            Fused list of (document, score) tuples
        """
        pass


class ReciprocalRankFusion(ResultFusionStrategy):
    """
    Reciprocal Rank Fusion (RRF) implementation.
    
    RRF is a popular method for combining ranked lists that doesn't require
    score normalization and is robust across different scoring systems.
    
    Formula: RRF_score = sum(1 / (k + rank_i)) for each list where item appears
    """
    
    def __init__(self, 
                 k: int = None, 
                 semantic_weight: float = None, 
                 keyword_weight: float = None):
        """
        Initialize RRF fusion strategy.
        
        Args:
            k: RRF parameter - controls fusion aggressiveness (defaults to standard value)
            semantic_weight: Weight for semantic search results
            keyword_weight: Weight for keyword search results
        """
        fusion_config = get_fusion_config("reciprocal_rank_fusion")
        self.k = k or fusion_config.k_parameter
        self.semantic_weight = semantic_weight or fusion_config.semantic_weight
        self.keyword_weight = keyword_weight or fusion_config.keyword_weight
    
    def fuse(self, 
             semantic_results: List[Tuple[Document, float]], 
             keyword_results: List[Tuple[Document, float]],
             **kwargs) -> List[Tuple[Document, float]]:
        """
        Apply Reciprocal Rank Fusion to combine results.
        
        Args:
            semantic_results: Semantic search results
            keyword_results: Keyword search results
            
        Returns:
            Fused results sorted by RRF score
        """
        # Create mapping from document ID to document and track all unique docs
        doc_map: Dict[str, Document] = {}
        rrf_scores: Dict[str, float] = defaultdict(float)
        source_info: Dict[str, List[str]] = defaultdict(list)
        
        # Runtime overrides
        local_k = kwargs.get('rrf_k', self.k)
        try:
            local_k = int(local_k) if local_k is not None else 60
            if local_k <= 0:
                local_k = 60
        except Exception:
            local_k = 60
        alpha = kwargs.get('alpha', None)
        if alpha is not None:
            try:
                alpha = float(alpha)
                if 0.0 <= alpha <= 1.0:
                    semantic_w = alpha
                    keyword_w = 1.0 - alpha
                else:
                    semantic_w = self.semantic_weight
                    keyword_w = self.keyword_weight
            except Exception:
                semantic_w = self.semantic_weight
                keyword_w = self.keyword_weight
        else:
            semantic_w = self.semantic_weight
            keyword_w = self.keyword_weight

        # Process semantic results
        for rank, (doc, score) in enumerate(semantic_results, 1):
            doc_id = self._get_doc_id(doc)
            doc_map[doc_id] = doc
            rrf_scores[doc_id] += semantic_w * (1.0 / (local_k + rank))
            source_info[doc_id].append("semantic")
        
        # Process keyword results
        for rank, (doc, score) in enumerate(keyword_results, 1):
            doc_id = self._get_doc_id(doc)
            doc_map[doc_id] = doc
            rrf_scores[doc_id] += keyword_w * (1.0 / (local_k + rank))
            source_info[doc_id].append("keyword")
        
        # Create final results with enhanced metadata
        fused_results = []
        for doc_id, rrf_score in rrf_scores.items():
            doc = doc_map[doc_id]
            
            # Enhance document metadata with fusion information
            if hasattr(doc, 'metadata'):
                md = doc.metadata.model_copy() if hasattr(doc.metadata, "model_copy") else (doc.metadata.copy() if hasattr(doc.metadata, 'copy') else {})
            else:
                md = {}
            # Attach enrichment into custom map for pydantic metadata
            if hasattr(md, 'custom'):
                custom = dict(getattr(md, 'custom', {}) or {})
                custom.update({
                    'rrf_score': rrf_score,
                    'fusion_sources': source_info[doc_id],
                    'found_in_both': len(source_info[doc_id]) > 1
                })
                md.custom = custom
            else:
                md.update({
                    'rrf_score': rrf_score,
                    'fusion_sources': source_info[doc_id],
                    'found_in_both': len(source_info[doc_id]) > 1
                })
            doc.metadata = md
            
            fused_results.append((doc, rrf_score))
        
        # Sort by RRF score (descending)
        fused_results.sort(key=lambda x: x[1], reverse=True)
        
        logger.debug(f"RRF fusion: {len(semantic_results)} semantic + {len(keyword_results)} keyword → {len(fused_results)} fused results")
        
        return fused_results
    
    def _get_doc_id(self, doc: Document) -> str:
        """Extract document ID for deduplication."""
        if hasattr(doc, 'id'):
            return doc.id
        elif hasattr(doc, 'metadata') and 'id' in doc.metadata:
            return doc.metadata['id']
        else:
            # Fallback: use content hash
            return str(hash(doc.content))


class WeightedScoreFusion(ResultFusionStrategy):
    """
    Simple weighted score fusion strategy.
    
    Combines results by normalizing scores and applying weights.
    """
    
    def __init__(self, semantic_weight: float = None, keyword_weight: float = None):
        """
        Initialize weighted fusion strategy.
        
        Args:
            semantic_weight: Weight for semantic scores (defaults to standard value)
            keyword_weight: Weight for keyword scores (defaults to standard value)
        """
        fusion_config = get_fusion_config("weighted_fusion")
        self.semantic_weight = semantic_weight or fusion_config.semantic_weight
        self.keyword_weight = keyword_weight or fusion_config.keyword_weight
        self.keyword_weight = keyword_weight or fusion_config.keyword_weight
    
    def fuse(self, 
             semantic_results: List[Tuple[Document, float]], 
             keyword_results: List[Tuple[Document, float]],
             **kwargs) -> List[Tuple[Document, float]]:
        """
        Apply weighted score fusion.
        
        Args:
            semantic_results: Semantic search results
            keyword_results: Keyword search results
            
        Returns:
            Fused results sorted by weighted score
        """
        # Inputs should already be 0..1 normalized by upstream steps:
        # - Semantic: distance_to_similarity/SQL normalization
        # - Keyword: normalize_bm25_score
        # We only clamp to [0,1] to guard against edge cases.
        semantic_scores = self._clamp_scores([score for _, score in semantic_results])
        keyword_scores = self._clamp_scores([score for _, score in keyword_results])
        
        # Create document maps
        semantic_doc_map = {self._get_doc_id(doc): (doc, norm_score) 
                           for (doc, _), norm_score in zip(semantic_results, semantic_scores)}
        keyword_doc_map = {self._get_doc_id(doc): (doc, norm_score) 
                          for (doc, _), norm_score in zip(keyword_results, keyword_scores)}
        
        # Combine scores
        all_doc_ids = set(semantic_doc_map.keys()) | set(keyword_doc_map.keys())
        fused_results = []
        
        for doc_id in all_doc_ids:
            semantic_score = semantic_doc_map.get(doc_id, (None, 0.0))[1]
            keyword_score = keyword_doc_map.get(doc_id, (None, 0.0))[1]
            
            # Get document (prefer semantic if available)
            doc = (semantic_doc_map.get(doc_id) or keyword_doc_map.get(doc_id))[0]
            
            # Calculate weighted score
            final_score = (self.semantic_weight * semantic_score + 
                           self.keyword_weight * keyword_score)
            
            # Enhance metadata
            if hasattr(doc, 'metadata'):
                md = doc.metadata.model_copy() if hasattr(doc.metadata, "model_copy") else (doc.metadata.copy() if hasattr(doc.metadata, 'copy') else {})
            else:
                md = {}
            if hasattr(md, 'custom'):
                custom = dict(getattr(md, 'custom', {}) or {})
                custom.update({
                    'semantic_score': semantic_score,
                    'keyword_score': keyword_score,
                    'weighted_score': final_score
                })
                md.custom = custom
            else:
                md.update({
                    'semantic_score': semantic_score,
                    'keyword_score': keyword_score,
                    'weighted_score': final_score
                })
            doc.metadata = md
            
            fused_results.append((doc, final_score))
        
        # Sort by final score
        fused_results.sort(key=lambda x: x[1], reverse=True)
        
        return fused_results
    
    def _clamp_scores(self, scores: List[float]) -> List[float]:
        """Clamp scores to 0..1, assuming upstream normalization already applied."""
        clamped: List[float] = []
        for s in scores:
            try:
                v = float(s)
            except Exception:
                v = 0.0
            if v < 0.0:
                v = 0.0
            elif v > 1.0:
                v = 1.0
            clamped.append(v)
        return clamped
    
    def _get_doc_id(self, doc: Document) -> str:
        """Extract document ID for deduplication."""
        if hasattr(doc, 'id'):
            return doc.id
        elif hasattr(doc, 'metadata') and 'id' in doc.metadata:
            return doc.metadata['id']
        else:
            return str(hash(doc.content))


class BordaCountFusion(ResultFusionStrategy):
    """
    Borda Count fusion strategy.
    
    Assigns points based on rank position and sums across result lists.
    """
    
    def fuse(self, 
             semantic_results: List[Tuple[Document, float]], 
             keyword_results: List[Tuple[Document, float]],
             **kwargs) -> List[Tuple[Document, float]]:
        """
        Apply Borda Count fusion.
        
        Args:
            semantic_results: Semantic search results
            keyword_results: Keyword search results
            
        Returns:
            Fused results sorted by Borda score
        """
        doc_map: Dict[str, Document] = {}
        borda_scores: Dict[str, float] = defaultdict(float)
        
        # Assign Borda points for semantic results
        for rank, (doc, score) in enumerate(semantic_results):
            doc_id = self._get_doc_id(doc)
            doc_map[doc_id] = doc
            points = len(semantic_results) - rank
            borda_scores[doc_id] += points
        
        # Assign Borda points for keyword results
        for rank, (doc, score) in enumerate(keyword_results):
            doc_id = self._get_doc_id(doc)
            doc_map[doc_id] = doc
            points = len(keyword_results) - rank
            borda_scores[doc_id] += points
        
        # Create final results
        fused_results = []
        for doc_id, borda_score in borda_scores.items():
            doc = doc_map[doc_id]
            
            # Enhance metadata
            if hasattr(doc, 'metadata'):
                md = doc.metadata.model_copy() if hasattr(doc.metadata, "model_copy") else (doc.metadata.copy() if hasattr(doc.metadata, 'copy') else {})
            else:
                md = {}
            if hasattr(md, 'custom'):
                custom = dict(getattr(md, 'custom', {}) or {})
                custom['borda_score'] = borda_score
                md.custom = custom
            else:
                md['borda_score'] = borda_score
            doc.metadata = md
            
            fused_results.append((doc, borda_score))
        
        # Sort by Borda score
        fused_results.sort(key=lambda x: x[1], reverse=True)
        
        return fused_results
    
    def _get_doc_id(self, doc: Document) -> str:
        """Extract document ID for deduplication."""
        if hasattr(doc, 'id'):
            return doc.id
        elif hasattr(doc, 'metadata') and 'id' in doc.metadata:
            return doc.metadata['id']
        else:
            return str(hash(doc.content))


class FusionStrategyFactory:
    """Factory for creating fusion strategies."""
    
    @staticmethod
    def create_strategy(strategy_name: str = "rrf", **kwargs) -> ResultFusionStrategy:
        """
        Create fusion strategy by name.
        
        Args:
            strategy_name: Name of strategy ("rrf", "weighted", "borda")
            **kwargs: Strategy-specific parameters
            
        Returns:
            Fusion strategy instance
        """
        if strategy_name == "rrf":
            return ReciprocalRankFusion(**kwargs)
        elif strategy_name == "weighted":
            return WeightedScoreFusion(**kwargs)
        elif strategy_name == "borda":
            return BordaCountFusion(**kwargs)
        else:
            raise ValueError(f"Unknown fusion strategy: {strategy_name}")