from pathlib import Path

from agentflow_core.extensions import (
    AgentFlowAPI,
    AgentFlowExtension,
    ExtensionApiRouterMount,  # example addition
)


def setup(af: AgentFlowAPI) -> None:
    from hello_extension.agents import AGENT_NAME, Greeter
    from hello_extension.api import router  # example addition
    from hello_extension.greetings import PICK_GREETING  # example addition
    from hello_extension.tools import TOOL_NAME

    af.agents.add(AGENT_NAME, Greeter, tools=[TOOL_NAME, "load_skill", "retrieval"])
    af.agents.tool_defaults(AGENT_NAME, [PICK_GREETING])  # example addition
    af.routes.add("hello.api", router, mount=ExtensionApiRouterMount.API_V1)  # example addition


extension = AgentFlowExtension(
    id="hello-extension",
    version="0.1.0",
    setup=setup,
    content_root=Path(__file__).resolve().parent / "content",
)
