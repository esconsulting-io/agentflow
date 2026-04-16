import asyncio
import os

from fastapi import APIRouter, Depends

from app.endpoints.shared import get_agent_registry
from config.settings import MAIN_AGENT_NAME
from framework.database.connection import health_check_database, set_current_tenant
from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import get_current_principal, get_current_user

router = APIRouter(tags=["system"])

logger = get_logger()


@router.get("/")
async def root():
    return {
        "status": "ok",
        "message": "AgentFlow API is running",
        "version": "1.0.0",
        "docs_url": "/docs",
        "redoc_url": "/redoc",
    }


@router.get("/agents", dependencies=[Depends(get_current_principal)])
async def list_agents():
    response_agents = []
    registry = get_agent_registry()
    agent_configs = await registry.list_active_agents()
    loaded_agents = await asyncio.gather(
        *(registry.get_agent_by_id(cfg.agent_id, use_cache=True) for cfg in agent_configs),
        return_exceptions=True,
    )
    for cfg, agent in zip(agent_configs, loaded_agents, strict=False):
        if isinstance(agent, Exception) or agent is None:
            continue
        try:
            agent_dict = agent.to_dict()
            agent_dict["id"] = cfg.agent_id
            agent_dict["status"] = "active"
            response_agents.append(agent_dict)
        except Exception as e:
            logger.error(f"Error fetching info for agent '{agent.name}': {e}", exc_info=True)
    logger.info(f"Returning {len(response_agents)} agents via /agents endpoint")
    return response_agents


@router.get("/tools", dependencies=[Depends(get_current_user)])
async def list_all_tools():
    try:
        from framework.registry import global_tool_registry
        from framework.utils.icon_resolver import IconResolver

        all_tools = []
        # Get all tools including tenant's user-created tools
        scoped_tools = await global_tool_registry.list_all_tools_scoped()
        # Get tenant state for target agent info
        tenant_state = await global_tool_registry.get_tenant_state()
        for tool in scoped_tools:
            # Check tenant-specific assignments first, fall back to global
            target_agents = tenant_state.get_tool_target_agents(tool.name)
            if not target_agents:
                target_agents = global_tool_registry._tool_target_agents.get(tool.name, set())
            if target_agents:
                primary_agent_name = MAIN_AGENT_NAME if MAIN_AGENT_NAME in target_agents else next(iter(target_agents))
            else:
                primary_agent_name = MAIN_AGENT_NAME

            # Resolve icon metadata
            icon_metadata = IconResolver.get_icon_metadata(
                icon=getattr(tool, "icon", None),
                icon_type=getattr(tool, "icon_type", None),
                icon_color=getattr(tool, "icon_color", None),
                icon_variant=getattr(tool, "icon_variant", None),
                animation_type=getattr(tool, "animation_type", None),
            )

            tool_entry = {
                "id": tool.id,
                "name": tool.name,
                "label": getattr(tool, "label", None),
                "description": tool.description or "",
                "parameters": tool.input_schema_openai or {},
                "group": getattr(tool, "group", None),
                "tags": getattr(tool, "tags", []),
                "icon": icon_metadata.get("icon"),
                "icon_type": icon_metadata.get("type"),
                "icon_url": icon_metadata.get("url"),
                "icon_display": icon_metadata.get("display"),
                "icon_variant": getattr(tool, "icon_variant", None),
                "icon_color": getattr(tool, "icon_color", None),
                "animation_type": getattr(tool, "animation_type", None),
                "target_agents": list(target_agents) if target_agents else ["all"],
                "agent_name": primary_agent_name,
                "is_capability_tool": global_tool_registry.is_capability_tool(tool.name),
            }
            all_tools.append(tool_entry)
        logger.info(f"Returning {len(all_tools)} tools from global registry")
        return all_tools
    except Exception as e:
        logger.error(f"Error listing tools from global registry: {e}", exc_info=True)
        # Fallback to per-agent enumeration
        from framework.utils.icon_resolver import IconResolver

        all_tools = []
        registry = get_agent_registry()
        agent_configs = await registry.list_active_agents()
        loaded_agents = await asyncio.gather(
            *(registry.get_agent_by_id(cfg.agent_id, use_cache=True) for cfg in agent_configs),
            return_exceptions=True,
        )
        for cfg, agent in zip(agent_configs, loaded_agents, strict=False):
            if isinstance(agent, Exception) or agent is None:
                continue
            try:
                tools_internal = agent.tool_manager.list_tools(format="internal")
                for tool_dict in tools_internal:
                    # Resolve icon metadata
                    icon_metadata = IconResolver.get_icon_metadata(
                        icon=tool_dict.get("icon"),
                        icon_type=tool_dict.get("icon_type"),
                        icon_color=tool_dict.get("icon_color"),
                        icon_variant=tool_dict.get("icon_variant"),
                        animation_type=tool_dict.get("animation_type"),
                    )

                    tool_with_agent = {
                        "id": tool_dict.get("id", tool_dict.get("name", "")),
                        "name": tool_dict.get("name", ""),
                        "label": tool_dict.get("label"),
                        "description": tool_dict.get("description", ""),
                        "parameters": tool_dict.get("input_schema_openai", {}),
                        "group": tool_dict.get("group", None),
                        "tags": tool_dict.get("tags", []),
                        "icon": icon_metadata.get("icon"),
                        "icon_type": icon_metadata.get("type"),
                        "icon_url": icon_metadata.get("url"),
                        "icon_display": icon_metadata.get("display"),
                        "icon_variant": tool_dict.get("icon_variant", None),
                        "icon_color": tool_dict.get("icon_color", None),
                        "animation_type": tool_dict.get("animation_type", None),
                        "agent_id": cfg.agent_id,
                        "agent_name": agent.name,
                    }
                    all_tools.append(tool_with_agent)
            except Exception as e:
                logger.error(f"Error fetching tools for agent '{agent.name}': {e}", exc_info=True)
        logger.info(f"Returning {len(all_tools)} tools via fallback method")
        return all_tools


@router.get("/system/info", dependencies=[Depends(get_current_user)])
async def get_system_info():
    try:
        registry = get_agent_registry()
        agent_count = len(registry)
        agents_info = []
        agent_configs = await registry.list_active_agents()
        loaded_agents = await asyncio.gather(
            *(registry.get_agent_by_id(cfg.agent_id, use_cache=True) for cfg in agent_configs),
            return_exceptions=True,
        )
        for cfg, agent in zip(agent_configs, loaded_agents, strict=False):
            if isinstance(agent, Exception) or agent is None:
                continue
            try:
                agent_dict = agent.to_dict()
                agent_dict["id"] = cfg.agent_id
                agent_dict["status"] = "active"
                agents_info.append(agent_dict)
            except (RuntimeError, OSError) as e:
                logger.warning(f"Error getting info for agent {cfg.agent_id}: {e}")
        try:
            from app.endpoints.knowledge_bases.helpers import list_kbs_from_database

            kbs = await list_kbs_from_database()
            kb_count = len(kbs)
        except (RuntimeError, OSError) as e:
            logger.warning(f"Error getting KB count: {e}")
            kb_count = 0
        return {
            "status": "operational",
            "version": "2.0.0",
            "agents": {"count": agent_count, "details": agents_info},
            "knowledge_bases": {"count": kb_count},
            "capabilities": {
                "streaming": True,
                "event_system": True,
                "tool_calling": True,
                "knowledge_retrieval": True,
                "agent_management": True,
            },
            "endpoints": {
                "agents": "/agents",
                "agent_chat": "/agent/{id}/chat",
                "agent_run": "/agent/{id}/run",
                "tools": "/tools",
                "knowledge_bases": "/knowledge-bases",
                "system_info": "/system/info",
            },
        }
    except Exception as e:
        logger.error(f"Error getting system info: {e}", exc_info=True)
        return {"status": "error", "error": str(e)}


@router.get("/health")
async def health_check():
    import time as _time

    try:
        from framework.database.connection import get_current_tenant

        health_status = {"status": "healthy", "timestamp": _time.time(), "checks": {}}

        tenant_name = get_current_tenant() or os.getenv("TENANT")

        # Without tenant context (e.g. ALB health probe), return basic liveness.
        # Tenant-scoped checks (DB, agents, KBs) require a tenant and are skipped.
        if not tenant_name:
            health_status["checks"]["service"] = {
                "status": "healthy",
                "message": "Service is running (no tenant context — tenant-scoped checks skipped)",
            }
            return health_status

        # --- Tenant-scoped checks below ---
        set_current_tenant(tenant_name)

        # Database connectivity
        try:
            db_healthy = await health_check_database()
            health_status["checks"]["database"] = {
                "status": "healthy" if db_healthy else "unhealthy",
                "message": "Database connection verified" if db_healthy else "Database connection failed",
                "tenant": tenant_name,
            }
            if not db_healthy:
                health_status["status"] = "unhealthy"
        except (RuntimeError, OSError) as e:
            health_status["checks"]["database"] = {"status": "error", "error": str(e)}
            health_status["status"] = "degraded"

        # Agent registry
        try:
            registry = get_agent_registry()
            if registry.is_initialized():
                stats = registry.get_cache_stats()
                health_status["checks"]["agent_registry"] = {
                    "status": "healthy",
                    "cached_agents": stats.get("total_cached", 0),
                }
            else:
                health_status["checks"]["agent_registry"] = {
                    "status": "healthy",
                    "message": "Registry available (not yet initialized for this tenant)",
                }
        except (RuntimeError, OSError) as e:
            health_status["checks"]["agent_registry"] = {"status": "unhealthy", "error": str(e)}
            health_status["status"] = "unhealthy"

        # Knowledge bases
        try:
            from app.endpoints.knowledge_bases.helpers import list_kbs_from_database

            kbs = await list_kbs_from_database()
            health_status["checks"]["knowledge_bases"] = {
                "status": "healthy",
                "kb_count": len(kbs),
            }
        except (RuntimeError, OSError) as e:
            health_status["checks"]["knowledge_bases"] = {"status": "unhealthy", "error": str(e)}
            health_status["status"] = "degraded"

        # Main agent
        try:
            registry = get_agent_registry()
            main_agent = await registry.get_agent_by_name(MAIN_AGENT_NAME)
            if main_agent:
                health_status["checks"]["main_agent"] = {
                    "status": "healthy",
                    "agent_name": main_agent.name,
                }
            else:
                health_status["checks"]["main_agent"] = {
                    "status": "unhealthy",
                    "error": "Main agent not found",
                }
                health_status["status"] = "unhealthy"
        except (RuntimeError, OSError) as e:
            health_status["checks"]["main_agent"] = {"status": "unhealthy", "error": str(e)}
            health_status["status"] = "unhealthy"

        return health_status
    except Exception as e:
        logger.error(f"Error in health check: {e}", exc_info=True)
        return {"status": "unhealthy", "error": str(e), "timestamp": _time.time()}
