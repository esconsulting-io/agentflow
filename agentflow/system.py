"""
AgentFlow SDK System

System-level operations: health checks, info, and global queries.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from framework.logging.enhanced_logger import get_logger
from agentflow.client import Client

logger = get_logger()


@dataclass
class HealthStatus:
    """System health status."""
    
    status: str  # "healthy", "unhealthy", "degraded"
    timestamp: float
    checks: dict[str, Any]
    
    @property
    def is_healthy(self) -> bool:
        return self.status == "healthy"
    
    @classmethod
    def from_api_response(cls, data: dict[str, Any]) -> "HealthStatus":
        return cls(
            status=data.get("status", "unknown"),
            timestamp=data.get("timestamp", 0),
            checks=data.get("checks", {}),
        )


@dataclass
class SystemInfo:
    """System information."""
    
    status: str
    version: str
    agent_count: int
    kb_count: int
    capabilities: dict[str, bool]
    endpoints: dict[str, str]
    agents: list[dict[str, Any]]
    
    @classmethod
    def from_api_response(cls, data: dict[str, Any]) -> "SystemInfo":
        agents_data = data.get("agents", {})
        return cls(
            status=data.get("status", "unknown"),
            version=data.get("version", "unknown"),
            agent_count=agents_data.get("count", 0),
            kb_count=data.get("knowledge_bases", {}).get("count", 0),
            capabilities=data.get("capabilities", {}),
            endpoints=data.get("endpoints", {}),
            agents=agents_data.get("details", []),
        )


class System:
    """
    SDK interface for system-level operations.
    
    Provides methods for health checks, system info, and global queries.
    
    Example:
        from agentflow import System
        
        # Check system health
        health = await System.health()
        print(f"Status: {health.status}")
        
        # Get system info
        info = await System.info()
        print(f"Agents: {info.agent_count}")
        
        # Check if API is reachable
        if await System.ping():
            print("API is up!")
    """
    
    @classmethod
    async def ping(cls, client: Client | None = None) -> bool:
        """
        Check if the API is reachable.
        
        Returns:
            True if API responds, False otherwise
        """
        client = client or Client.get_instance()
        try:
            response = await client.get("/")
            return response.get("status") == "ok"
        except Exception:
            return False
    
    @classmethod
    async def health(cls, client: Client | None = None) -> HealthStatus:
        """
        Get detailed health status of the system.
        
        Returns:
            HealthStatus with status and component checks
        """
        client = client or Client.get_instance()
        response = await client.get("/health")
        return HealthStatus.from_api_response(response)
    
    @classmethod
    async def info(cls, client: Client | None = None) -> SystemInfo:
        """
        Get system information including agents, KBs, and capabilities.
        
        Returns:
            SystemInfo with counts and details
        """
        client = client or Client.get_instance()
        response = await client.get("/system/info")
        return SystemInfo.from_api_response(response)
    
    @classmethod
    async def version(cls, client: Client | None = None) -> str:
        """
        Get the API version.
        
        Returns:
            Version string
        """
        client = client or Client.get_instance()
        response = await client.get("/")
        return response.get("version", "unknown")

