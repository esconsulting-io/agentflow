# Tool Development Guide

This guide covers how to create and manage tools in the AgentFlow system using the automatic discovery system.

## 🚀 Quick Start

Creating a new tool is now extremely simple - just use the `@tool` decorator:

```python
from framework import tool

@tool(
    agent="MasterAgent",
    tags=["utility", "example"],
    group="Examples",
    icon="sparkles"
)
async def my_new_tool(input_text: str) -> dict:
    """
    Example tool that processes text.
    
    Args:
        input_text: The text to process
        
    Returns:
        dict: Processed result
    """
    # Your tool logic here
    result = {"processed": input_text.upper()}
    return result
```

**That's it!** Your tool will be automatically discovered and registered during startup. No manual imports or configuration needed.

## 🎯 Automatic Discovery System

### How It Works

1. **Module Loading**: During startup, the system automatically loads all modules in the `tools/` directory
2. **Decorator Scanning**: The system scans loaded modules for functions with `@tool` decorators
3. **Automatic Registration**: Tools are automatically registered with their target agents
4. **Zero Maintenance**: No manual imports or `__init__.py` files to maintain

### Key Benefits

- ✅ **Zero Maintenance**: Just add `@tool` decorator and you're done
- ✅ **No Import Errors**: No manual imports means no import-related bugs
- ✅ **Faster Development**: Add tools without touching multiple files
- ✅ **Clean Codebase**: No boilerplate import code to maintain

## 📝 Tool Decorator Parameters

```python
@tool(
    agent="MasterAgent",           # Required: Target agent name
    tags=["category", "type"],     # Optional: Tool categorization
    group="Tool Group",            # Optional: UI grouping
    icon="icon_name",              # Optional: UI icon
    description="Tool description" # Optional: Override docstring
)
```

### Agent Parameter

Specify which agent the tool should be registered with:

```python
@tool(agent="MasterAgent")        # Register with MasterAgent
@tool(agent="SalesforceAgent")    # Register with SalesforceAgent  
@tool(agent="CustomAgent")        # Register with custom agent
```

### Tags for Organization

Use tags to categorize and organize tools:

```python
@tool(
    agent="MasterAgent",
    tags=["weather", "forecast", "current"]  # Multiple tags
)
```

### Groups for UI Organization

Group related tools together in the UI:

```python
@tool(
    agent="MasterAgent",
    group="Weather & Environment"  # UI grouping
)
```

## 📁 File Organization

### Recommended Structure

```
tools/
├── basic/           # Basic utility tools
│   ├── calculator.py
│   ├── weather.py
│   └── text_processing.py
├── internal/        # Internal capability tools
│   ├── planning.py
│   ├── reasoning.py
│   └── retrieval.py
├── research/        # Research and search tools
│   ├── web_search.py
│   └── deep_research.py
└── salesforce/      # Platform-specific tools
    ├── accounts.py
    └── opportunities.py
```

### Package `__init__.py` Files

Since the discovery system is automatic, `__init__.py` files should be minimal:

```python
"""
Tool Package

All tools are automatically discovered via @tool decorators.
"""
```

**Do NOT include manual imports** - they're not needed and add maintenance overhead.

## 🔧 Tool Implementation Patterns

### Simple Synchronous Tool

```python
@tool(
    agent="MasterAgent",
    tags=["utility"],
    group="Basic Tools"
)
def simple_calculator(a: float, b: float, operation: str) -> dict:
    """Perform basic arithmetic operations."""
    
    operations = {
        "add": a + b,
        "subtract": a - b,
        "multiply": a * b,
        "divide": a / b if b != 0 else float('inf')
    }
    
    return {
        "result": operations.get(operation, "Invalid operation"),
        "operation": f"{a} {operation} {b}"
    }
```

### Async Tool with Streaming

```python
from typing import AsyncGenerator, Any

@tool(
    agent="MasterAgent",
    tags=["async", "streaming"],
    group="Advanced Tools"
)
async def streaming_processor(
    data: str,
    **kwargs
) -> AsyncGenerator[Any, None]:
    """Process data with streaming output."""
    
    # Yield progress updates
    yield {"phase": "start", "message": "Processing started"}
    
    # Simulate work
    for i in range(5):
        await asyncio.sleep(0.1)
        yield {"progress": f"Step {i+1}/5 completed"}
    
    # Final result
    yield {
        "phase": "complete",
        "result": f"Processed: {data}",
        "total_steps": 5
    }
```

### Tool with Error Handling

```python
@tool(
    agent="MasterAgent",
    tags=["robust", "error-handling"],
    group="Reliable Tools"
)
async def robust_tool(input_data: str) -> dict:
    """Tool with comprehensive error handling."""
    
    try:
        # Validate input
        if not input_data.strip():
            return {"error": "Input data cannot be empty"}
        
        # Process data
        result = await process_data(input_data)
        
        return {
            "success": True,
            "result": result,
            "processed_at": datetime.now().isoformat()
        }
        
    except ValueError as e:
        return {"error": f"Invalid input: {str(e)}"}
    except Exception as e:
        logger.error(f"Unexpected error in robust_tool: {e}")
        return {"error": "An unexpected error occurred"}
```

## 🧪 Testing Tools

### Unit Testing

```python
import pytest
from tools.basic.calculator import simple_calculator

def test_calculator_addition():
    result = simple_calculator(5, 3, "add")
    assert result["result"] == 8
    assert result["operation"] == "5 add 3"

def test_calculator_division_by_zero():
    result = simple_calculator(10, 0, "divide")
    assert result["result"] == float('inf')
```

### Integration Testing

```python
import pytest
from framework.agents.agent import Agent

@pytest.mark.asyncio
async def test_tool_registration():
    """Test that tools are automatically registered."""
    
    agent = Agent(name="TestAgent")
    
    # Tools should be automatically discovered
    tools = agent.get_tools()
    tool_names = [tool.name for tool in tools]
    
    assert "simple_calculator" in tool_names
```

## 🔄 Migration from Manual System

If you have existing tools with manual imports, here's how to migrate:

### Before (Manual System)

```python
# tools/basic/__init__.py
from .calculator import add_numbers, subtract_numbers
from .weather import get_weather  
from .text import process_text

__all__ = [
    'add_numbers',
    'subtract_numbers', 
    'get_weather',
    'process_text'
]
```

### After (Automatic System)

```python
# tools/basic/__init__.py
"""
Basic Tools Package

All tools are automatically discovered via @tool decorators.
"""
```

**That's it!** Remove all the manual imports and exports - the system handles everything automatically.

## 📚 Best Practices

### 1. Use Clear, Descriptive Names

```python
# ✅ Good
@tool(agent="MasterAgent")
def get_weather_forecast(location: str, days: int = 5) -> dict:
    pass

# ❌ Avoid
@tool(agent="MasterAgent") 
def weather(loc: str, d: int = 5) -> dict:
    pass
```

### 2. Provide Comprehensive Docstrings

```python
@tool(agent="MasterAgent")
def analyze_sentiment(text: str) -> dict:
    """
    Analyze the sentiment of the given text.
    
    This tool uses natural language processing to determine whether
    the sentiment of the input text is positive, negative, or neutral.
    
    Args:
        text: The text to analyze for sentiment
        
    Returns:
        dict: Contains sentiment score (-1 to 1), label, and confidence
        
    Example:
        >>> analyze_sentiment("I love this product!")
        {"sentiment": 0.8, "label": "positive", "confidence": 0.95}
    """
    # Implementation here
```

### 3. Use Type Hints

```python
from typing import Optional, List, Dict, Any

@tool(agent="MasterAgent")
async def search_documents(
    query: str,
    limit: Optional[int] = 10,
    filters: Optional[Dict[str, Any]] = None
) -> List[Dict[str, Any]]:
    """Search documents with type safety."""
    # Implementation here
```

### 4. Handle Errors Gracefully

```python
@tool(agent="MasterAgent")
def api_call_tool(endpoint: str) -> dict:
    """Make API calls with proper error handling."""
    
    try:
        response = requests.get(endpoint, timeout=10)
        response.raise_for_status()
        return {"success": True, "data": response.json()}
    
    except requests.exceptions.Timeout:
        return {"error": "Request timed out"}
    except requests.exceptions.RequestException as e:
        return {"error": f"Request failed: {str(e)}"}
    except Exception as e:
        logger.error(f"Unexpected error: {e}")
        return {"error": "An unexpected error occurred"}
```

## 🚀 Advanced Features

### Parameter Validation

```python
from pydantic import BaseModel, Field

class WeatherInput(BaseModel):
    location: str = Field(
        description="Location for weather query. Use full state names for US cities: 'Boston, Massachusetts'"
    )
    units: str = Field(
        default="metric",
        description="Temperature units: 'metric' (Celsius), 'imperial' (Fahrenheit)"
    )

@tool(agent="MasterAgent")
async def get_weather(location: str, units: str = "metric") -> dict:
    """Get weather with parameter validation."""
    # Validation happens automatically via type hints
```

### Capability Tools

Tools that provide agent capabilities should follow specific patterns:

```python
from framework.models.executable import Event, EventType

@tool(
    agent="MasterAgent",
    tags=["capability", "reasoning"],
    group="Agent Capabilities"
)
async def reasoning_tool(
    question: str,
    context: Optional[str] = None,
    **kwargs
) -> AsyncGenerator[Any, None]:
    """Reasoning capability tool."""
    
    try:
        # Yield progress events
        yield Event(
            type=EventType.TOOL_START,
            content={"message": "Starting reasoning process"}
        )
        
        # Do reasoning work
        result = await perform_reasoning(question, context)
        
        yield Event(
            type=EventType.TOOL_COMPLETE,
            content={"result": result}
        )
        
    except Exception as e:
        yield Event(
            type=EventType.TOOL_ERROR,
            content={"error": str(e)}
        )
```

## 🛠️ Debugging Tools

### Enable Debug Logging

```python
import logging
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

@tool(agent="MasterAgent")
def debug_tool(input_data: str) -> dict:
    """Tool with debug logging."""
    
    logger.debug(f"Processing input: {input_data}")
    
    # Tool logic
    result = process(input_data)
    
    logger.debug(f"Generated result: {result}")
    return result
```

### Test Tool Registration

```python
# Check if tool was registered
from framework.registry import deferred_tool_registrations

print("Registered tools:")
for tool_reg in deferred_tool_registrations:
    print(f"- {tool_reg['name']}")
```

## 📖 Examples

See the following files for complete examples:

- `tools/basic/calculator.py` - Simple synchronous tools
- `tools/basic/weather.py` - API integration tools  
- `tools/internal/retrieval.py` - Capability tools with streaming
- `tools/research/web_search.py` - Async tools with error handling

## 🔗 Related Documentation

- [Python Best Practices](PYTHON_BEST_PRACTICES.md) - Tool patterns and standards
- [API Endpoints](API_ENDPOINTS.md) - Testing tool endpoints
- [Architecture Overview](DESIGN_REQUIREMENTS.md) - System architecture 

## Documenting Capability Options

When building capability tools (e.g., retrieval), document each option with:
- What it controls (e.g., dynamic_threshold_percentile: computes Pxx of semantic scores to filter semantic hits)
- When to enable (e.g., long-tail queries with variable density)
- Trade-offs (e.g., percentile filtering can drop borderline relevant chunks; MMR improves diversity at small relevance cost)
- Defaults (source of truth is `config/search_defaults.yaml` → `global_search_defaults`)

Recommended defaults for retrieval:
- search_type: hybrid
- top_k: 5
- similarity_threshold: from preset or global default
- dynamic_threshold_percentile: null (off) unless you need adaptive recall control
- mmr_lambda: 0.5 for balanced relevance/diversity
- enable_query_rewrite/expansion/HyDE: off by default; enable for research workflows
- surrounding chunks: off by default; enable with neighboring_chunks_count for summarization contexts

Tools should accept overrides but fall back to global defaults, so agents can "just call" them. Prefer optional params in tool schema over required flags. 