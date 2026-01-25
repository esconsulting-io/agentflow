"""
Distance metrics for vector similarity (Agno-compatible).

This module defines distance metrics used for vector similarity search.
"""

from enum import Enum


class Distance(Enum):
    """
    Distance metrics for vector similarity search.
    
    Attributes:
        cosine: Cosine distance (default, best for normalized embeddings)
        l2: Euclidean (L2) distance
        max_inner_product: Maximum inner product (for non-normalized embeddings)
    """
    
    cosine = "cosine"
    l2 = "l2"
    max_inner_product = "max_inner_product"
    
    @classmethod
    def from_string(cls, value: str) -> "Distance":
        """Convert string to Distance enum."""
        value_lower = value.lower().replace("_", "").replace("-", "")
        
        if value_lower in ("cosine", "cos"):
            return cls.cosine
        elif value_lower in ("l2", "euclidean"):
            return cls.l2
        elif value_lower in ("maxinnerproduct", "innerproduct", "ip", "dot"):
            return cls.max_inner_product
        else:
            raise ValueError(f"Unknown distance metric: {value}. Use 'cosine', 'l2', or 'max_inner_product'")

