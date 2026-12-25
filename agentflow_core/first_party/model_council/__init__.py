"""Model Council's implementation and artifact content contribution."""

from pathlib import Path

from agentflow_core.agents.implementations import AgentImplementations
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.extensions import AgentFlowExtension, register_agent_tool_defaults


def register() -> None:
    from agentflow_core.first_party.model_council import (  # noqa: PLC0415  # LAYER-1[registration]: only the enabled Model Council extension registers its tool and prompt blocks
        tool as _tool,  # noqa: F401 - register the actual tool
    )
    from agentflow_core.first_party.model_council.agent import (  # noqa: PLC0415  # LAYER-1[registration]: only the enabled Model Council extension registers its tool and prompt blocks
        MODEL_COUNCIL_AGENT_NAME,
        ModelCouncilAgent,
    )

    AgentImplementations.register_implementation(MODEL_COUNCIL_AGENT_NAME, ModelCouncilAgent)
    register_agent_tool_defaults(MAIN_AGENT_NAME, ("model_council",))
    register_agent_tool_defaults(MODEL_COUNCIL_AGENT_NAME, ("get_url_context", "search_web"))


extension = AgentFlowExtension(
    id="agentflow-model-council",
    version="0.1.0",
    register=register,
    content_root=Path(__file__).resolve().parent / "content",
)
