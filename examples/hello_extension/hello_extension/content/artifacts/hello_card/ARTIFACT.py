from agentflow_core.extensions.api.artifacts import artifact
from hello_extension.agents import AGENT_NAME


@artifact(
    name="hello_card",
    label="Greeting card",
    description="Display a visitor's greeting on a card.",
    agent=AGENT_NAME,
)
def summarize(content):
    """Send a greeting as `<hello_card>{"message":"Hello, Sam!"}</hello_card>`."""
    return {"title": content["message"]}
