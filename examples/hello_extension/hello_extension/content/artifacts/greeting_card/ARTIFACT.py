"""A greeting presented as a card in chat."""

from agentflow_core.extensions.api.artifacts import artifact


@artifact(
    name="greeting_card",
    label="Greeting card",
    description="Show a personalized greeting in the recipient's language.",
    agent="HelloAgent",
)
def summarize(content):
    """Send one greeting as `<greeting_card>{"language":"French","message":"Bonjour, Camille !"}</greeting_card>`."""
    return {"title": f"Greeting in {content['language']}", "preview": content["message"]}
