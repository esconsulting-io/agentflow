"""HTTP agent lookup; background consumers use the canonical framework catalog."""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentflow_core.agent_catalog.shared_registry import get_agent_registry
from agentflow_core.agents import catalog as agent_catalog_service
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.domain_errors import http_domain_boundary
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.error_codes import ErrorCode

if TYPE_CHECKING:
    from agentflow_core.agents.agent import Agent

get_active_agent_catalog_entry = http_domain_boundary(agent_catalog_service.get_active_agent_catalog_entry)


async def require_main_agent(*, detail: str = "MainAgent not available") -> Agent:
    """Resolve the installation's root agent for a trusted HTTP adapter."""
    agent = await get_agent_registry().get_agent_by_name(MAIN_AGENT_NAME)
    if agent is None:
        raise ApiError(503, ErrorCode.MAIN_AGENT_UNAVAILABLE, detail)
    return agent
