"""
Tool Cache Management API

Endpoints for proactive cache warming to eliminate latency when users
change tool selections in the frontend. Includes debouncing and rate limiting
to prevent API spam from rapid tool selection changes.
"""

import time
from typing import Dict, List

from fastapi import APIRouter, HTTPException, Path, Depends
from pydantic import BaseModel
from framework.middleware.auth0_middleware import Auth0User, get_current_user

from framework.logging.enhanced_logger import get_logger
from .shared import get_agent_by_id

# Router with authentication required for all routes
router = APIRouter(
    prefix="/api/agents",
    tags=["cache"],
    dependencies=[Depends(get_current_user)]
)
logger = get_logger()


class CacheWarmingRateLimit:
    """
    Rate limiter for cache warming requests to prevent abuse.
    
    Designed for frontend debouncing scenarios where users might rapidly
    change tool selections. Provides a safety net against API spam.
    """
    
    def __init__(self, max_requests: int = 20, window_seconds: int = 60):
        """
        Initialize rate limiter.
        
        Args:
            max_requests: Maximum requests per agent per time window
            window_seconds: Time window in seconds
        """
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.requests: Dict[str, List[float]] = {}  # agent_id -> timestamps
    
    def can_warm(self, agent_id: str) -> bool:
        """
        Check if cache warming is allowed for this agent.
        
        Args:
            agent_id: ID of the agent requesting cache warming
            
        Returns:
            True if warming is allowed, False if rate limited
        """
        now = time.time()
        
        # Initialize tracking for new agents
        if agent_id not in self.requests:
            self.requests[agent_id] = []
        
        # Clean old requests outside window
        self.requests[agent_id] = [
            req_time for req_time in self.requests[agent_id] 
            if now - req_time < self.window_seconds
        ]
        
        # Check if under limit
        if len(self.requests[agent_id]) >= self.max_requests:
            return False
            
        # Record this request
        self.requests[agent_id].append(now)
        return True
    
    def get_remaining_requests(self, agent_id: str) -> int:
        """Get number of remaining requests for this agent."""
        if agent_id not in self.requests:
            return self.max_requests
            
        now = time.time()
        active_requests = [
            req_time for req_time in self.requests[agent_id] 
            if now - req_time < self.window_seconds
        ]
        
        return max(0, self.max_requests - len(active_requests))


# Global rate limiter instance
rate_limiter = CacheWarmingRateLimit(max_requests=20, window_seconds=60)


class ToolCacheWarmRequest(BaseModel):
    """Request to warm tool cache for specific selections."""
    selected_tools: list[str]


class ToolCacheWarmResponse(BaseModel):
    """Response from cache warming operation."""
    agent_id: str
    tools_warmed: int
    cache_key: str
    cache_hit: bool  # Whether this selection was already cached


@router.post("/{agent_id}/warm-tools")
async def warm_tool_cache(
    request: ToolCacheWarmRequest,
    agent_id: str = Path(..., description="The agent ID")
) -> ToolCacheWarmResponse:
    """
    Warm tool definition cache for specific tool selection.
    
    This endpoint is designed for frontend debouncing scenarios where users
    change tool selections. Includes rate limiting to prevent abuse from
    rapid tool selection changes.
    
    Recommended frontend usage:
    - 300ms debounce on tool selection changes
    - Only call after user stops changing selections
    
    Args:
        agent_id: ID of the agent to warm cache for
        request: Tool selection to warm cache for
        
    Returns:
        Cache warming results including hit/miss status
        
    Raises:
        429: Rate limit exceeded (too many warming requests)
        404: Agent not found
        500: Cache warming error
    """
    try:
        # Rate limiting check
        if not rate_limiter.can_warm(agent_id):
            remaining = rate_limiter.get_remaining_requests(agent_id)
            logger.warning(f"Cache warming rate limited for agent {agent_id}, remaining: {remaining}")
            raise HTTPException(
                status_code=429, 
                detail=f"Cache warming rate limit exceeded. Try again later. Remaining requests: {remaining}"
            )
        
        agent = await get_agent_by_id(agent_id)
        
        # Check if already cached
        cache_key = "|".join(sorted(request.selected_tools)) if request.selected_tools else "all_tools"
        cache_hit = False
        
        if hasattr(agent, '_tool_definitions_cache') and cache_key in agent._tool_definitions_cache:
            cache_hit = True
            tools = agent._tool_definitions_cache[cache_key]
            logger.debug(f"Cache hit for agent {agent_id}, key: {cache_key}")
        else:
            # Pre-warm the cache for this selection
            tools = agent.get_filtered_tool_definitions(request.selected_tools)
            logger.info(f"Warmed cache for agent {agent_id} with {len(tools)} tools, key: {cache_key}")
        
        return ToolCacheWarmResponse(
            agent_id=agent_id,
            tools_warmed=len(tools),
            cache_key=cache_key,
            cache_hit=cache_hit
        )
        
    except HTTPException:
        raise  # Re-raise HTTP exceptions (like rate limiting)
    except Exception as e:
        logger.error(f"Error warming tool cache for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Cache warming failed: {str(e)}")


@router.post("/{agent_id}/invalidate-cache")
async def invalidate_tool_cache(
    agent_id: str = Path(..., description="The agent ID")
):
    """
    Invalidate tool definition cache for an agent.
    
    Useful for development or when tool configurations change.
    """
    try:
        agent = await get_agent_by_id(agent_id)
        agent.invalidate_tool_cache()
        
        logger.info(f"Invalidated tool cache for agent {agent_id}")
        
        return {
            "agent_id": agent_id,
            "cache_invalidated": True
        }
        
    except Exception as e:
        logger.error(f"Error invalidating cache for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Cache invalidation failed: {str(e)}")
