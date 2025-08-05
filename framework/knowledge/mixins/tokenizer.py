"""
Shared tokenization utilities for BM25 and keyword search.

This module provides consistent tokenization logic that can be used across
different vector database implementations.
"""

import re
from typing import List
from abc import ABC, abstractmethod
from framework.knowledge.search_config import get_performance_constant


class TokenizerStrategy(ABC):
    """Abstract base class for tokenization strategies."""
    
    @abstractmethod
    def tokenize(self, text: str) -> List[str]:
        """Tokenize text into a list of tokens."""
        pass


class BM25Tokenizer(TokenizerStrategy):
    """
    Standard BM25 tokenizer with proper handling of case, punctuation, and word boundaries.
    
    This tokenizer provides consistent behavior across all vector database implementations
    and follows BM25 best practices.
    """
    
    def __init__(self, min_token_length: int = None, to_lowercase: bool = None):
        """
        Initialize the tokenizer.
        
        Args:
            min_token_length: Minimum length for tokens to be included (defaults to standard value)
            to_lowercase: Whether to convert text to lowercase (defaults to standard value)
        """
        from framework.knowledge.search_config import _load_search_config
        config = _load_search_config()
        self.min_token_length = min_token_length or config.tokenization.get("min_token_length", 2)
        self.to_lowercase = to_lowercase if to_lowercase is not None else config.tokenization.get("default_case_conversion", True)
    
    def tokenize(self, text: str) -> List[str]:
        """
        Tokenize text using BM25-optimized strategy.
        
        Args:
            text: Input text to tokenize
            
        Returns:
            List of tokens
            
        Example:
            >>> tokenizer = BM25Tokenizer()
            >>> tokens = tokenizer.tokenize("Hello, world! This is a test.")
            >>> print(tokens)
            ['hello', 'world', 'this', 'is', 'test']
        """
        if not text:
            return []
        
        # Convert to lowercase if requested
        if self.to_lowercase:
            text = text.lower()
        
        # Extract word tokens using regex (handles punctuation and boundaries)
        tokens = re.findall(r'\b\w+\b', text)
        
        # Filter by minimum token length
        if self.min_token_length > 1:
            tokens = [token for token in tokens if len(token) >= self.min_token_length]
        
        return tokens
    
    def tokenize_corpus(self, documents: List[str]) -> List[List[str]]:
        """
        Tokenize a corpus of documents.
        
        Args:
            documents: List of document strings
            
        Returns:
            List of tokenized documents
        """
        return [self.tokenize(doc) for doc in documents]


class CodeAwareTokenizer(TokenizerStrategy):
    """
    Tokenizer optimized for code content.
    
    Handles programming language tokens, preserves identifiers, and
    treats code symbols appropriately.
    """
    
    def __init__(self, preserve_case: bool = True, include_symbols: bool = True):
        """
        Initialize the code-aware tokenizer.
        
        Args:
            preserve_case: Whether to preserve original case (important for code)
            include_symbols: Whether to include code symbols as tokens
        """
        self.preserve_case = preserve_case
        self.include_symbols = include_symbols
    
    def tokenize(self, text: str) -> List[str]:
        """
        Tokenize text with code-aware strategy.
        
        Args:
            text: Input text (potentially code)
            
        Returns:
            List of tokens including identifiers and optionally symbols
        """
        if not text:
            return []
        
        # For code, we want to preserve case and handle symbols differently
        if self.include_symbols:
            # Include common programming symbols as separate tokens
            tokens = re.findall(r'\b\w+\b|[{}()\[\]<>=!&|+\-*/]', text)
        else:
            # Standard word extraction
            tokens = re.findall(r'\b\w+\b', text)
        
        if not self.preserve_case:
            tokens = [token.lower() for token in tokens]
        
        # Filter very short tokens but keep meaningful ones for code
        tokens = [token for token in tokens if len(token) >= 1]
        
        return tokens


class TokenizerFactory:
    """Factory for creating appropriate tokenizers based on content type."""
    
    @staticmethod
    def create_tokenizer(content_type: str = "general") -> TokenizerStrategy:
        """
        Create appropriate tokenizer for content type.
        
        Args:
            content_type: Type of content ("general", "code", "academic")
            
        Returns:
            Appropriate tokenizer instance
        """
        if content_type == "code":
            return CodeAwareTokenizer()
        elif content_type == "academic":
            # Academic content might benefit from longer tokens
            return BM25Tokenizer(min_token_length=3, to_lowercase=True)
        else:  # general
            return BM25Tokenizer()