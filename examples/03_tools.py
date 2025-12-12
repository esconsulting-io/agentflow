"""
AgentFlow SDK - Tools

Creating, registering, and using tools with agents.
"""

import asyncio
import agentflow as af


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
    af.Client(endpoint="http://localhost:8000")
    
    # First, create an agent to work with
    agent = await af.Agent.create(
        name="ToolDemoAgent",
        system_prompt="You are an assistant with access to various tools.",
    )
    print(f"Created agent: {agent.name}")
    
    # =========================================================================
    # CREATE TOOLS
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("CREATING TOOLS")
    print("=" * 60)
    
    # Method 1: Pass a function directly - RECOMMENDED
    # The SDK extracts name, description (from docstring), and code automatically!
    calculator_tool = await agent.register_tool(calculate)
    print(f"Created and registered: {calculator_tool.name}")
    print(f"  Description: {calculator_tool.description}")
    
    # Method 2: Pass a function with extra options
    weather_tool = await agent.register_tool(
        get_weather,
        tags=["weather", "api"],
        group="External APIs",
    )
    print(f"Created and registered: {weather_tool.name}")
    print(f"  Description: {weather_tool.description}")
    
    # Method 3: Explicit parameters (legacy style, still supported)
    # Useful when function source isn't available or for dynamic tools
    converter = await agent.register_tool(
        "unit_converter",
        description="Convert between units of measurement",
        function_code="""
async def unit_converter(value: float, from_unit: str, to_unit: str) -> float:
    '''Convert a value from one unit to another.'''
    # Simplified conversion logic
    conversions = {
        ("km", "miles"): 0.621371,
        ("miles", "km"): 1.60934,
        ("kg", "lbs"): 2.20462,
        ("lbs", "kg"): 0.453592,
    }
    factor = conversions.get((from_unit, to_unit), 1.0)
    return value * factor
""",
        tags=["conversion", "utility"],
    )
    print(f"Created and registered: {converter.name} (explicit params)")
    
    # =========================================================================
    # READ TOOLS
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("READING TOOLS")
    print("=" * 60)
    
    # Get a specific tool
    fetched = await agent.get_tool("calculate")  # Uses function name
    print(f"Fetched tool: {fetched.name} - {fetched.description}")
    
    # List all tools for an agent
    tools = await agent.list_tools()
    print(f"Agent has {len(tools)} tools:")
    for tool in tools:
        print(f"  - {tool.name}: {tool.description}")
    
    # =========================================================================
    # UPDATE TOOLS
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("UPDATING TOOLS")
    print("=" * 60)
    
    # Update tool properties
    await calculator_tool.update(
        description="Advanced calculator with arithmetic operations",
        tags=["math", "utility", "calculator"],
    )
    print(f"Updated calculator description")
    
    # Enable approval requirement for sensitive tools
    await weather_tool.set_approval(enabled=True, timeout=60)
    print(f"Enabled approval for weather tool (60s timeout)")
    
    # Disable approval
    await weather_tool.set_approval(enabled=False)
    print(f"Disabled approval for weather tool")
    
    # =========================================================================
    # EXECUTE TOOLS (DRY RUN)
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("EXECUTING TOOLS")
    print("=" * 60)
    
    # Execute tool in sandbox (dry run)
    result = await calculator_tool.execute({
        "operation": "multiply",
        "a": 7,
        "b": 6,
    })
    print(f"Calculator result: {result}")
    
    # =========================================================================
    # USE TOOLS VIA AGENT
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("USING TOOLS VIA AGENT CHAT")
    print("=" * 60)
    
    # When you chat with the agent, it can use its registered tools
    response = await agent.chat("What's 15 multiplied by 23?")
    print(f"Agent response: {response[:200]}...")
    
    # =========================================================================
    # DELETE TOOLS
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("CLEANUP")
    print("=" * 60)
    
    # Unregister tool from agent (by function name)
    await agent.unregister_tool("calculate")
    print("Unregistered calculate from agent")
    
    # Or delete tool directly
    await weather_tool.delete()
    print("Deleted weather tool")
    
    # Clean up agent
    await agent.delete()
    print("Deleted agent")


if __name__ == "__main__":
    asyncio.run(main())

