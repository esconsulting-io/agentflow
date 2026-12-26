from agentflow_core.extensions.api.tools import tool

TOOL_NAME = "hello_greet"


@tool(name=TOOL_NAME, label="Greet visitor", description="Welcome a visitor by name.", icon="chat")
async def greet(person: str) -> dict[str, str]:
    """Welcome a visitor.

    Args:
        person: Name of the visitor.
    """
    return {"message": f"Hello, {person}!"}
