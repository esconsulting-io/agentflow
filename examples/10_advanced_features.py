"""
AgentFlow SDK - Advanced Features

Demonstrates:
1. Quick chat with default agent (af.chat)
2. Function-based tool registration
3. Typed responses with Pydantic
"""

import asyncio
import agentflow as af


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
    af.Client(endpoint="http://localhost:8000")
    
    # =========================================================================
    # FEATURE 1: QUICK CHAT (af.chat)
    # =========================================================================
    
    print("=" * 70)
    print("FEATURE 1: QUICK CHAT WITH DEFAULT AGENT")
    print("=" * 70)
    
    # Chat with the default agent (MasterAgent) - no setup needed!
    response = await af.chat("What can you help me with?")
    print(f"Default agent: {response[:200]}...\n")
    
    # Chat with a specific agent by name
    response = await af.chat("Hello!", agent="MasterAgent")
    print(f"Specific agent: {response[:200]}...\n")
    
    # =========================================================================
    # FEATURE 2: FUNCTION-BASED TOOL REGISTRATION
    # =========================================================================
    
    print("=" * 70)
    print("FEATURE 2: FUNCTION-BASED TOOL REGISTRATION")
    print("=" * 70)
    
    # Create an agent
    agent = await af.Agent.create(
        name="ToolDemoAgent",
        system_prompt="You are a helpful assistant with access to various tools.",
    )
    
    # OLD WAY (verbose):
    # await agent.register_tool(
    #     name="calculate",
    #     description="Perform a mathematical calculation",
    #     function_code='''async def calculate(operation, x, y): ...'''
    # )
    
    # NEW WAY (pythonic): Just pass the function!
    calc_tool = await agent.register_tool(calculate)
    print(f"Registered: {calc_tool.name}")
    print(f"  Description: {calc_tool.description}")
    
    weather_tool = await agent.register_tool(get_weather)
    print(f"Registered: {weather_tool.name}")
    print(f"  Description: {weather_tool.description}")
    
    search_tool = await agent.register_tool(search_documents)
    print(f"Registered: {search_tool.name}")
    print(f"  Description: {search_tool.description}")
    
    # You can still use the old way if you prefer
    await agent.register_tool(
        "custom_tool",
        description="A manually defined tool",
        function_code="async def custom_tool(x): return x * 2",
    )
    print("Registered: custom_tool (manual definition)\n")
    
    # List all registered tools
    tools = await agent.list_tools()
    print(f"Agent has {len(tools)} tools:")
    for t in tools:
        print(f"  - {t.name}")
    
    # =========================================================================
    # FEATURE 3: TYPED RESPONSES WITH PYDANTIC
    # =========================================================================
    
    print("\n" + "=" * 70)
    print("FEATURE 3: TYPED RESPONSES WITH PYDANTIC")
    print("=" * 70)
    
    # Import Pydantic for typed responses
    try:
        from pydantic import BaseModel, Field
    except ImportError:
        print("Pydantic not installed. Skipping typed response examples.")
        await agent.delete()
        return
    
    # Define response models
    class SentimentAnalysis(BaseModel):
        """Analysis of text sentiment."""
        sentiment: str = Field(description="positive, negative, or neutral")
        confidence: float = Field(description="Confidence score 0-1")
        key_phrases: list[str] = Field(description="Key phrases that influenced the analysis")
    
    class TaskExtraction(BaseModel):
        """Extracted tasks from text."""
        tasks: list[str] = Field(description="List of actionable tasks")
        priority: str = Field(description="high, medium, or low")
        deadline: str | None = Field(description="Deadline if mentioned")
    
    class WeatherReport(BaseModel):
        """Structured weather report."""
        temperature: int
        conditions: str
        recommendation: str
    
    # Get typed sentiment analysis
    print("\n--- Sentiment Analysis ---")
    sentiment = await agent.chat(
        "Analyze the sentiment: 'I absolutely love this new feature! It makes everything so much easier.'",
        response_model=SentimentAnalysis,
    )
    print(f"Sentiment: {sentiment.sentiment}")
    print(f"Confidence: {sentiment.confidence}")
    print(f"Key phrases: {sentiment.key_phrases}")
    
    # Get typed task extraction
    print("\n--- Task Extraction ---")
    tasks = await agent.chat(
        "Extract tasks from: 'We need to finish the report by Friday, review the budget, and schedule a team meeting.'",
        response_model=TaskExtraction,
    )
    print(f"Tasks: {tasks.tasks}")
    print(f"Priority: {tasks.priority}")
    print(f"Deadline: {tasks.deadline}")
    
    # Get typed weather report
    print("\n--- Weather Report ---")
    weather = await agent.chat(
        "Give me a weather report for a sunny 75°F day.",
        response_model=WeatherReport,
    )
    print(f"Temperature: {weather.temperature}°F")
    print(f"Conditions: {weather.conditions}")
    print(f"Recommendation: {weather.recommendation}")
    
    # =========================================================================
    # COMBINING FEATURES
    # =========================================================================
    
    print("\n" + "=" * 70)
    print("COMBINING ALL FEATURES")
    print("=" * 70)
    
    class CalculationResult(BaseModel):
        """Result of a calculation."""
        expression: str
        result: float
        explanation: str
    
    # Use quick chat with typed response
    calc_result = await af.chat(
        "Calculate 15 * 23 and explain the result",
        agent=agent,  # Use our agent with the calculate tool
        response_model=CalculationResult,
    )
    print(f"Expression: {calc_result.expression}")
    print(f"Result: {calc_result.result}")
    print(f"Explanation: {calc_result.explanation}")
    
    # =========================================================================
    # CLEANUP
    # =========================================================================
    
    print("\n" + "=" * 70)
    print("CLEANUP")
    print("=" * 70)
    
    await agent.delete()
    print("Deleted agent")


if __name__ == "__main__":
    asyncio.run(main())

