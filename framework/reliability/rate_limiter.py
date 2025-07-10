"""
Rate limiting utilities for controlling request rates.

This module provides token bucket rate limiting to protect against
API rate limits and prevent overwhelming external services.
"""

import time
import asyncio
import logging
from typing import Optional, Dict, Any
from dataclasses import dataclass
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

@dataclass
class RateLimiterConfig:
    """Configuration for rate limiter."""
    requests_per_second: float
    burst_size: Optional[int] = None
    name: Optional[str] = None

class RateLimiter:
    """Token bucket rate limiter for controlling request rates."""
    
    def __init__(
        self, 
        requests_per_second: float, 
        burst_size: Optional[int] = None,
        name: Optional[str] = None
    ):
        """
        Initialize rate limiter with token bucket algorithm.
        
        Args:
            requests_per_second: Maximum requests per second
            burst_size: Maximum burst size (default: 2x requests_per_second)
            name: Optional name for logging
        """
        self.requests_per_second = requests_per_second
        self.burst_size = burst_size or int(requests_per_second * 2)
        self.name = name or "RateLimiter"
        
        # Token bucket state
        self.tokens = self.burst_size
        self.last_update = time.time()
        self._lock = asyncio.Lock()
        
        # Statistics
        self.total_requests = 0
        self.total_wait_time = 0.0
        self.rate_limited_requests = 0
        
        logger.info(f"{self.name} initialized: {requests_per_second} req/s, burst: {self.burst_size}")
    
    async def acquire(self, tokens: int = 1) -> bool:
        """
        Try to acquire tokens from the bucket.
        
        Args:
            tokens: Number of tokens to acquire
            
        Returns:
            bool: True if tokens were acquired, False otherwise
        """
        async with self._lock:
            self._refill_tokens()
            
            if self.tokens >= tokens:
                self.tokens -= tokens
                self.total_requests += 1
                return True
            
            return False
    
    async def wait_for_tokens(self, tokens: int = 1, timeout: Optional[float] = None) -> float:
        """
        Wait until tokens are available.
        
        Args:
            tokens: Number of tokens to acquire
            timeout: Maximum time to wait (None for no timeout)
            
        Returns:
            float: Total time waited
            
        Raises:
            asyncio.TimeoutError: If timeout is exceeded
        """
        start_time = time.time()
        total_wait_time = 0.0
        
        while not await self.acquire(tokens):
            if timeout and (time.time() - start_time) > timeout:
                raise asyncio.TimeoutError(f"Rate limiter timeout after {timeout}s")
            
            # Calculate sleep time based on token deficit
            sleep_time = tokens / self.requests_per_second
            await asyncio.sleep(sleep_time)
            total_wait_time += sleep_time
        
        if total_wait_time > 0:
            self.total_wait_time += total_wait_time
            self.rate_limited_requests += 1
            logger.debug(f"{self.name} rate limited request, waited {total_wait_time:.2f}s")
        
        return total_wait_time
    
    def _refill_tokens(self):
        """Refill tokens based on time elapsed."""
        now = time.time()
        elapsed = now - self.last_update
        
        # Add tokens based on elapsed time
        tokens_to_add = elapsed * self.requests_per_second
        self.tokens = min(self.burst_size, self.tokens + tokens_to_add)
        self.last_update = now
    
    async def get_stats(self) -> Dict[str, Any]:
        """Get rate limiter statistics."""
        async with self._lock:
            self._refill_tokens()
            
            return {
                "name": self.name,
                "requests_per_second": self.requests_per_second,
                "burst_size": self.burst_size,
                "current_tokens": self.tokens,
                "total_requests": self.total_requests,
                "rate_limited_requests": self.rate_limited_requests,
                "total_wait_time": self.total_wait_time,
                "avg_wait_time": self.total_wait_time / self.rate_limited_requests if self.rate_limited_requests > 0 else 0.0,
                "rate_limit_percentage": (self.rate_limited_requests / self.total_requests * 100) if self.total_requests > 0 else 0.0
            }
    
    async def reset_stats(self):
        """Reset statistics."""
        async with self._lock:
            self.total_requests = 0
            self.total_wait_time = 0.0
            self.rate_limited_requests = 0
            logger.info(f"{self.name} statistics reset")
    
    def __repr__(self) -> str:
        return f"RateLimiter(name='{self.name}', rps={self.requests_per_second}, burst={self.burst_size})"

class GlobalRateLimiter:
    """Global rate limiter manager for system-wide rate limiting."""
    
    def __init__(self):
        self._limiters: Dict[str, RateLimiter] = {}
        self._lock = asyncio.Lock()
    
    async def get_limiter(
        self, 
        name: str, 
        requests_per_second: float, 
        burst_size: Optional[int] = None
    ) -> RateLimiter:
        """Get or create a rate limiter by name."""
        async with self._lock:
            if name not in self._limiters:
                self._limiters[name] = RateLimiter(
                    requests_per_second=requests_per_second,
                    burst_size=burst_size,
                    name=name
                )
                logger.info(f"Created global rate limiter: {name}")
            
            return self._limiters[name]
    
    async def acquire(self, name: str, tokens: int = 1) -> bool:
        """Acquire tokens from named rate limiter."""
        if name not in self._limiters:
            raise ValueError(f"Rate limiter '{name}' not found")
        
        return await self._limiters[name].acquire(tokens)
    
    async def wait_for_tokens(
        self, 
        name: str, 
        tokens: int = 1, 
        timeout: Optional[float] = None
    ) -> float:
        """Wait for tokens from named rate limiter."""
        if name not in self._limiters:
            raise ValueError(f"Rate limiter '{name}' not found")
        
        return await self._limiters[name].wait_for_tokens(tokens, timeout)
    
    async def get_all_stats(self) -> Dict[str, Dict[str, Any]]:
        """Get statistics for all rate limiters."""
        async with self._lock:
            stats = {}
            for name, limiter in self._limiters.items():
                stats[name] = await limiter.get_stats()
            return stats
    
    async def reset_all_stats(self):
        """Reset statistics for all rate limiters."""
        async with self._lock:
            for limiter in self._limiters.values():
                await limiter.reset_stats()
    
    def list_limiters(self) -> list:
        """List all rate limiter names."""
        return list(self._limiters.keys())

# Global instance
global_rate_limiter = GlobalRateLimiter()

# Convenience functions
async def create_rate_limiter(
    name: str, 
    requests_per_second: float, 
    burst_size: Optional[int] = None
) -> RateLimiter:
    """Create a global rate limiter."""
    return await global_rate_limiter.get_limiter(name, requests_per_second, burst_size)

async def rate_limit(name: str, tokens: int = 1, timeout: Optional[float] = None) -> float:
    """Rate limit using global rate limiter."""
    return await global_rate_limiter.wait_for_tokens(name, tokens, timeout) 