"""Public tool authoring contracts."""

from agentflow_core.base_client import BaseClientSingleton, depends_on_client, get_client
from agentflow_core.context.tool_context import (
    ensure_request_cache,
    get_auth_principal,
    get_bearer_token,
    get_conversation_id,
    get_conversation_metadata,
    get_effective_user_subject,
    get_tenant_id,
    get_user_id,
)
from agentflow_core.datasets import CACHE_ID_TOKEN
from agentflow_core.decorators import tool
from agentflow_core.exceptions import FrameworkError, ToolError
from agentflow_core.goals import GOAL_STATE_TOOL_NAMES
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.approval_models import RequiredApproval
from agentflow_core.observability.usage_context import get_agent_id
from agentflow_core.tool_arguments import AppliesWhen
from agentflow_core.tools.progress import ToolProgress
from agentflow_core.tools.result_summarizers import (
    TTL_COMMS,
    TTL_CRM,
    TTL_METADATA,
    TTL_REALTIME,
    register_cached_tool,
    summarize_record_list,
)
from agentflow_core.tools.runtime_context import (
    ToolRuntimeContext,
    ToolRuntimeSnapshot,
    build_tool_runtime_context,
    require_runtime_user_id,
)
from agentflow_core.tools.streaming import AwaitableToolStream
from agentflow_core.utils.kwargs_utils import build_call_id

__all__ = [
    "ToolRuntimeSnapshot",
    "build_tool_runtime_context",
    "require_runtime_user_id",
    "build_call_id",
    "AuthenticatedPrincipal",
    "AppliesWhen",
    "AwaitableToolStream",
    "BaseClientSingleton",
    "CACHE_ID_TOKEN",
    "GOAL_STATE_TOOL_NAMES",
    "FrameworkError",
    "RequiredApproval",
    "TTL_COMMS",
    "TTL_CRM",
    "TTL_METADATA",
    "TTL_REALTIME",
    "ToolError",
    "ToolProgress",
    "ToolRuntimeContext",
    "depends_on_client",
    "ensure_request_cache",
    "get_agent_id",
    "get_auth_principal",
    "get_bearer_token",
    "get_client",
    "get_conversation_id",
    "get_conversation_metadata",
    "get_effective_user_subject",
    "get_tenant_id",
    "get_user_id",
    "register_cached_tool",
    "summarize_record_list",
    "tool",
]
