"""Model Council's implementation and artifact content contribution."""

from pathlib import Path

from framework.extensions import AgentFlowExtension


def register() -> None:
    from config.settings import MAIN_AGENT_NAME
    from framework.agents.agent_factory import AgentFactory
    from framework.extensions import register_agent_tool_defaults
    from framework.first_party.model_council import tool as _tool  # noqa: F401 - register the actual tool
    from framework.first_party.model_council.agent import MODEL_COUNCIL_AGENT_NAME, ModelCouncilAgent

    AgentFactory.register_implementation(MODEL_COUNCIL_AGENT_NAME, ModelCouncilAgent)
    register_agent_tool_defaults(MAIN_AGENT_NAME, ("model_council",))
    register_agent_tool_defaults(MODEL_COUNCIL_AGENT_NAME, ("get_url_context", "search_web"))


extension = AgentFlowExtension(
    id="agentflow-model-council",
    version="0.1.0",
    register=register,
    content_root=Path(__file__).resolve().parent / "content",
)
