"""
AgentFlow SDK - Advanced Features

Demonstrates:
1. Quick chat with default agent (af.chat)
2. Function-based tool registration
3. Typed responses with Pydantic
"""

import asyncio
import inspect
import json
import os
import uuid

import httpx


# =============================================================================
# FEATURE 1: FUNCTION-BASED TOOL REGISTRATION
# =============================================================================

# Define tools as regular Python functions
# The SDK extracts name, description (from docstring), and code automatically

async def calculate(operation: str, x: float, y: float) -> float:
    """
    Perform a mathematical calculation.
    
    Args:
        operation: One of 'add', 'subtract', 'multiply', 'divide'
        x: First number
        y: Second number
        
    Returns:
        Result of the calculation
    """
    if operation == "add":
        return x + y
    elif operation == "subtract":
        return x - y
    elif operation == "multiply":
        return x * y
    elif operation == "divide":
        return x / y if y != 0 else float('inf')
    else:
        raise ValueError(f"Unknown operation: {operation}")


async def get_weather(city: str) -> dict:
    """
    Get the current weather for a city.
    
    Args:
        city: Name of the city
        
    Returns:
        Weather data including temperature and conditions
    """
    # Mock implementation
    return {
        "city": city,
        "temperature": 72,
        "conditions": "Sunny",
        "humidity": 45,
    }


async def search_documents(query: str, limit: int = 5) -> list[dict]:
    """
    Search internal documents for relevant information.
    
    Args:
        query: Search query
        limit: Maximum number of results
        
    Returns:
        List of matching documents
    """
    # Mock implementation
    return [
        {"title": f"Document about {query}", "relevance": 0.95},
        {"title": f"Related to {query}", "relevance": 0.82},
    ]


async def main():
    base_url = os.getenv("AGENTFLOW_ENDPOINT", "http://localhost:8000")
    token = os.getenv("AGENTFLOW_TOKEN")
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    client = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=120.0)

    async def api_get(path: str, *, params: dict | None = None):
        r = await client.get(path, params=params)
        r.raise_for_status()
        return r.json()

    async def api_post(path: str, payload: dict | None = None):
        r = await client.post(path, json=payload)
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
    root = next(
        (a for a in agents if a.get("name") == "MainAgent"), None
    ) or next((a for a in agents if a.get("id")), None)
    if not root:
        raise RuntimeError("No agents found. Is the server seeded/started?")
    root_id = root["id"]

    print("=" * 70)
    print("FEATURE 1: QUICK CHAT WITH DEFAULT AGENT")
    print("=" * 70)

    r = await api_post(
        f"/agent/{root_id}/chat",
        {
            "message": "What can you help me with?",
            "conversation_id": str(uuid.uuid4()),
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    print(f"Default agent: {_extract_content(r.get('events', []))[:200]}...\n")

    print("=" * 70)
    print("FEATURE 2: FUNCTION-BASED TOOL REGISTRATION")
    print("=" * 70)

    run_id = uuid.uuid4().hex[:8]
    calc_name = f"calculate_{run_id}"
    weather_name = f"get_weather_{run_id}"
    search_name = f"search_documents_{run_id}"
    custom_name = f"custom_tool_{run_id}"

    created = await api_post(
        f"/agent/{root_id}/subagents",
        {
            "name": f"ToolDemoAgent-{run_id}",
            "description": "Demo agent for advanced features",
            "system_prompt": "You are a helpful assistant with access to various tools.",
        },
    )
    agent_id = created["id"]

    calc_reg = await api_post(
        f"/agent/{agent_id}/tools",
        {
            "name": calc_name,
            "description": (calculate.__doc__ or "").strip() or "Perform a calculation",
            "function_code": inspect.getsource(calculate).replace(
                "async def calculate(",
                f"async def {calc_name}(",
                1,
            ),
            "group": "Examples",
        },
    )
    print(f"Registered: calculate (tool_id: {calc_reg['tool_id']})")

    weather_reg = await api_post(
        f"/agent/{agent_id}/tools",
        {
            "name": weather_name,
            "description": (get_weather.__doc__ or "").strip() or "Get weather",
            "function_code": inspect.getsource(get_weather).replace(
                "async def get_weather(",
                f"async def {weather_name}(",
                1,
            ),
            "group": "Examples",
        },
    )
    print(f"Registered: get_weather (tool_id: {weather_reg['tool_id']})")

    search_reg = await api_post(
        f"/agent/{agent_id}/tools",
        {
            "name": search_name,
            "description": (search_documents.__doc__ or "").strip() or "Search documents",
            "function_code": inspect.getsource(search_documents).replace(
                "async def search_documents(",
                f"async def {search_name}(",
                1,
            ),
            "group": "Examples",
        },
    )
    print(f"Registered: search_documents (tool_id: {search_reg['tool_id']})")

    await api_post(
        f"/agent/{agent_id}/tools",
        {
            "name": custom_name,
            "description": "A manually defined tool",
            "function_code": f"async def {custom_name}(x: int) -> int:\n    return x * 2",
            "group": "Examples",
        },
    )
    print("Registered: custom_tool (manual definition)\n")

    tools = await api_get(f"/agent/{agent_id}/tools")
    print(f"Agent has {len(tools)} tools:")
    for t in tools:
        print(f"  - {t.get('name')}")

    print("\n" + "=" * 70)
    print("FEATURE 3: TYPED RESPONSES WITH PYDANTIC")
    print("=" * 70)

    try:
        from pydantic import BaseModel, Field

        class SentimentAnalysis(BaseModel):
            sentiment: str = Field(description="positive, negative, or neutral")
            confidence: float = Field(description="Confidence score 0-1")
            key_phrases: list[str] = Field(description="Key phrases")

        schema = (
            SentimentAnalysis.model_json_schema()
            if hasattr(SentimentAnalysis, "model_json_schema")
            else SentimentAnalysis.schema()
        )
        prompt = (
            "Analyze the sentiment: 'I absolutely love this new feature!'\n\n"
            "Respond with valid JSON matching this schema:\n"
            f"```json\n{json.dumps(schema, indent=2)}\n```"
        )
        raw = await api_post(
            f"/agent/{agent_id}/chat",
            {
                "message": prompt,
                "conversation_id": str(uuid.uuid4()),
                "message_id": str(uuid.uuid4()),
                "stream": False,
            },
        )
        parsed = _extract_content(raw.get("events", []))
        try:
            sentiment = (
                SentimentAnalysis.model_validate_json(parsed)
                if hasattr(SentimentAnalysis, "model_validate_json")
                else SentimentAnalysis.parse_raw(parsed)
            )
            print(f"\nSentiment: {sentiment.sentiment} (confidence={sentiment.confidence})")
        except Exception:
            print("\nModel did not return valid JSON for typed parsing; skipping strict validation.")
    except ImportError:
        print("Pydantic not installed. Skipping typed response examples.")

    print("\n" + "=" * 70)
    print("CLEANUP")
    print("=" * 70)

    await api_delete(f"/agent/{agent_id}")
    print("Deleted agent")

    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())

