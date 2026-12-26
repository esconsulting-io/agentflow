"""The extension descriptor AgentFlow loads from ``AGENTFLOW_EXTENSION_MODULES=hello_extension.extension``."""

from pathlib import Path

from agentflow_core.extensions import AgentFlowAPI, AgentFlowExtension, ExtensionApiRouterMount


def setup(af: AgentFlowAPI) -> None:
    from hello_extension import api, tools  # noqa: F401  # importing tools runs the @tool decorators
    from hello_extension.agents import HelloAgent

    af.agents.add("HelloAgent", HelloAgent, tools={"pick_greeting"})
    af.routes.add("hello.api", api.router, mount=ExtensionApiRouterMount.API_V1)


extension = AgentFlowExtension(
    id="hello-extension",
    version="0.1.0",
    setup=setup,
    content_root=Path(__file__).resolve().parent / "content",
)
