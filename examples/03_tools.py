"""
AgentFlow SDK - Tools

Creating, registering, and using tools with agents.
"""

import asyncio
import inspect
import os
import uuid

import httpx


# =============================================================================
# DEFINE TOOLS AS FUNCTIONS
# =============================================================================

# The SDK extracts name, description (from docstring), and code automatically!

async def calculate(operation: str, a: float, b: float) -> float:
    """
    Performs basic arithmetic calculations.
    
    Args:
        operation: One of 'add', 'subtract', 'multiply', 'divide'
        a: First number
        b: Second number
        
    Returns:
        Result of the calculation
    """
    if operation == "add":
        return a + b
    elif operation == "subtract":
        return a - b
    elif operation == "multiply":
        return a * b
    elif operation == "divide":
        return a / b if b != 0 else float('inf')
    else:
        raise ValueError(f"Unknown operation: {operation}")


async def get_weather(city: str) -> dict:
    """
    Get current weather for a location.
    
    Args:
        city: Name of the city
        
    Returns:
        Weather data including temperature and conditions
    """
    # In production, this would call a real weather API
    return {
        "city": city,
        "temperature": 72,
        "conditions": "Sunny",
        "humidity": 45,
    }


async def main():
    base_url = os.getenv("AGENTFLOW_ENDPOINT", "http://localhost:8000")
    token = os.getenv("AGENTFLOW_TOKEN")
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    client = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=30.0)

    async def api_get(path: str, *, params: dict | None = None):
        r = await client.get(path, params=params)
        r.raise_for_status()
        return r.json()

    async def api_post(path: str, payload: dict | None = None):
        r = await client.post(path, json=payload)
        r.raise_for_status()
        return r.json()

    async def api_put(path: str, payload: dict | None = None):
        r = await client.put(path, json=payload)
        r.raise_for_status()
        return r.json()

    async def api_delete(path: str):
        r = await client.delete(path)
        r.raise_for_status()
        return r.json()

    def _extract_content(events: list[dict]) -> str:
        return "".join(
            e.get("content", "")
            for e in events
            if e.get("type") == "content" and isinstance(e.get("content"), str)
        )

    agents = await api_get("/agents")
    master = next((a for a in agents if a.get("name") in ("MasterAgent", "MainAgent")), None)
    if not master:
        raise RuntimeError("MasterAgent not found. Is the server seeded/started?")
    parent_agent_id = master["id"]

    created_agent = await api_post(
        f"/agent/{parent_agent_id}/subagents",
        {
            "name": "ToolDemoAgent",
            "description": "Demo agent for tool registration",
            "system_prompt": "You are an assistant with access to various tools.",
        },
    )
    agent_id = created_agent["id"]
    print(f"Created agent: ToolDemoAgent (ID: {agent_id})")

    # =========================================================================
    # CREATE TOOLS (POST /agent/{agent_id}/tools)
    # =========================================================================

    print("\n" + "=" * 60)
    print("CREATING TOOLS")
    print("=" * 60)

    calculator_register = await api_post(
        f"/agent/{agent_id}/tools",
        {
            "name": "calculate",
            "description": (calculate.__doc__ or "").strip() or "Performs calculations.",
            "function_code": inspect.getsource(calculate),
            "tags": ["math", "utility"],
            "group": "Examples",
            "require_approval": False,
        },
    )
    calculator_tool_id = calculator_register["tool_id"]
    print(f"Created and registered: calculate (tool_id: {calculator_tool_id})")

    weather_register = await api_post(
        f"/agent/{agent_id}/tools",
        {
            "name": "get_weather",
            "description": (get_weather.__doc__ or "").strip() or "Get current weather.",
            "function_code": inspect.getsource(get_weather),
            "tags": ["weather", "api"],
            "group": "External APIs",
            "require_approval": True,
        },
    )
    weather_tool_id = weather_register["tool_id"]
    print(f"Created and registered: get_weather (tool_id: {weather_tool_id})")

    converter_register = await api_post(
        f"/agent/{agent_id}/tools",
        {
            "name": "unit_converter",
            "description": "Convert between units of measurement",
            "function_code": """
async def unit_converter(value: float, from_unit: str, to_unit: str) -> float:
    '''Convert a value from one unit to another.'''
    conversions = {
        ("km", "miles"): 0.621371,
        ("miles", "km"): 1.60934,
        ("kg", "lbs"): 2.20462,
        ("lbs", "kg"): 0.453592,
    }
    factor = conversions.get((from_unit, to_unit), 1.0)
    return value * factor
""".strip(),
            "tags": ["conversion", "utility"],
            "group": "Examples",
            "require_approval": False,
        },
    )
    converter_tool_id = converter_register["tool_id"]
    print(f"Created and registered: unit_converter (tool_id: {converter_tool_id})")

    # =========================================================================
    # READ TOOLS
    # =========================================================================

    print("\n" + "=" * 60)
    print("READING TOOLS")
    print("=" * 60)

    tool_info = await api_get(f"/agent/{agent_id}/tools/{calculator_tool_id}")
    print(f"Fetched tool: {tool_info.get('name')} - {tool_info.get('description')}")

    tools = await api_get(f"/agent/{agent_id}/tools")
    print(f"Agent has {len(tools)} tools:")
    for tool in tools:
        print(f"  - {tool.get('name')}: {tool.get('description')}")

    # =========================================================================
    # UPDATE TOOLS (approval only)
    # =========================================================================

    print("\n" + "=" * 60)
    print("UPDATING TOOLS")
    print("=" * 60)

    await api_put(
        f"/agent/{agent_id}/tools/{weather_tool_id}/approval",
        {"enabled": True, "timeout": 60},
    )
    print("Enabled approval for get_weather (60s timeout)")

    await api_put(
        f"/agent/{agent_id}/tools/{weather_tool_id}/approval",
        {"enabled": False, "timeout": 60},
    )
    print("Disabled approval for get_weather")

    # =========================================================================
    # EXECUTE TOOLS (DRY RUN)
    # =========================================================================

    print("\n" + "=" * 60)
    print("EXECUTING TOOLS")
    print("=" * 60)

    dry_run = await api_post(
        f"/agent/{agent_id}/tools/dry-run",
        {
            "function_code": inspect.getsource(calculate),
            "arguments": {"operation": "multiply", "a": 7, "b": 6},
        },
    )
    print(f"Calculator dry-run result: {dry_run}")

    # =========================================================================
    # USE TOOLS VIA AGENT CHAT
    # =========================================================================

    print("\n" + "=" * 60)
    print("USING TOOLS VIA AGENT CHAT")
    print("=" * 60)

    conversation_id = str(uuid.uuid4())
    chat = await api_post(
        f"/agent/{agent_id}/chat",
        {
            "message": "What's 15 multiplied by 23?",
            "conversation_id": conversation_id,
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    print(f"Agent response: {_extract_content(chat.get('events', []))[:200]}...")

    # =========================================================================
    # CLEANUP
    # =========================================================================

    print("\n" + "=" * 60)
    print("CLEANUP")
    print("=" * 60)

    await api_delete(f"/agent/{agent_id}/tools/{calculator_tool_id}")
    print("Deleted tool: calculate")

    await api_delete(f"/agent/{agent_id}/tools/{weather_tool_id}")
    print("Deleted tool: get_weather")

    await api_delete(f"/agent/{agent_id}/tools/{converter_tool_id}")
    print("Deleted tool: unit_converter")

    await api_delete(f"/agent/{agent_id}")
    print("Deleted agent: ToolDemoAgent")

    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())

