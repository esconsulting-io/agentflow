"""The extension descriptor AgentFlow loads from ``AGENTFLOW_EXTENSION_MODULES=hello_extension.extension``."""

from pathlib import Path

from framework.extensions import AgentFlowExtension


def register() -> None:
    """Register the extension's code: the agent implementation and its default tool."""
    from framework.extensions import register_agent_tool_defaults
    from framework.extensions.api.agents import AgentFactory
    from hello_extension import tools as _tools  # noqa: F401  # imports the @tool definitions
    from hello_extension.agent import HelloAgent

    AgentFactory.register_implementation("HelloAgent", HelloAgent)
    register_agent_tool_defaults("HelloAgent", {"pick_greeting"})


extension = AgentFlowExtension(
    id="hello-extension",
    version="0.1.0",
    register=register,
    content_root=Path(__file__).resolve().parent / "content",
)
