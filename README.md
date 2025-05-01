# Success Agents

A powerful agent system that integrates OpenAI's GPT models with custom tools for enhanced functionality and task automation.

## Overview

Success Agents is a full-stack application that creates an AI agent capable of using specialized tools to complete complex tasks. The system consists of a FastAPI backend that automatically discovers and executes tools, and a Vue.js frontend that provides a chat interface for interacting with the agent.

## Key Features

- **AI Agent Framework**: Robust modular framework supporting multiple agents and a wide array of tools
- **Sub-Agent Support**: Hierarchical agent system with specialized sub-agents for domain-specific tasks
- **Extensible Tool System**: Easily add new tools without modifying the core system
- **Automatic Tool Discovery**: Tools are automatically discovered and loaded at runtime
- **Streaming Responses**: Support for streaming responses from the agent for a more interactive experience
- **Error Handling**: Robust error handling and retry mechanisms for tool execution
- **Modern UI**: Responsive Vue.js frontend with TypeScript and Tailwind CSS
- **Tool Management**: Select which tools are available to the agent for each conversation
- **Salesforce Integration**: Comprehensive Salesforce tools including account summaries, bulk operations, and metadata retrieval
- **Data Processing**:
  - **Text to Structured Data**: Convert unstructured text to structured JSON based on specified fields
- **Modular Agent Architecture**: 
  - Separation of concerns between agent logic and conversation management
  - Dedicated ConversationManager for handling complex interaction flows
  - Enhanced tool management with dedicated ToolManager class
- **Advanced Streaming**:
  - Concurrent processing of tool calls and sub-agent responses
  - AsyncIO.Queue-based streaming for ordered event delivery
  - Timeline-based rendering of intermediate results
  - Proper sequencing of sub-agent thoughts and tool calls
- **Enhanced UI Features**:
  - Chronological display of sub-agent interactions
  - Clear separation between thoughts and tool calls
  - Real-time streaming of intermediate results
  - Improved error handling and display

## Project Structure

```
├── agent-server/              # FastAPI backend server
│   ├── main.py                # Server implementation, endpoints
│   ├── framework/             # Core agent framework
│   │   ├── __init__.py        # Makes 'framework' a Python package
│   │   ├── base_agent.py      # Base agent implementation
│   │   ├── base_tool.py       # Base tool implementation
│   │   ├── decorators.py      # Tool and agent registration decorators
│   │   ├── llm_service.py     # LLM service interface
│   │   ├── openai_utils.py    # Utility functions for OpenAI API
│   │   └── registry.py        # Tool and agent registry
│   ├── core/                  # Core system components
│   │   ├── __init__.py        # Makes 'core' a Python package
│   │   ├── bootstrap.py       # System initialization and bootstrapping
│   │   └── config.py          # Configuration management
│   ├── agents/                # Agent implementations
│   │   ├── __init__.py        # Makes 'agents' a Python package 
│   │   └── salesforce_agent.py # Salesforce-specific agent
│   ├── tools/                 # Custom tool implementations
│   │   ├── calculator.py      # Basic arithmetic operations
│   │   ├── search_web.py      # Web search functionality
│   │   ├── weather.py         # Weather information retrieval
│   │   ├── simulation_tools.py # Tools for testing and simulation
│   │   ├── text_to_structured_data.py # Convert text to structured data
│   │   └── salesforce/        # Salesforce integration tools
│   │       ├── __init__.py    # Makes 'salesforce' a tools package
│   │       ├── account_summary.py # Account summary generator
│   │       ├── account_notes.py # Account notes management
│   │       ├── client_singleton.py # Salesforce client singleton pattern
│   │       ├── salesforce_client.py # Core Salesforce API client
│   │       ├── salesforce_bulk.py # Bulk API integration
│   │       └── salesforce_metadata.py # Metadata API integration
│   ├── error_handling.py      # Error handling utilities
│   ├── prompts.py             # Prompt templates for agent interactions
│   ├── test_framework.py      # Test suite for the agent framework
│   ├── requirements.txt       # Backend dependencies
│   └── run_tests.py           # Script to run tests
│
├── web-app/                   # Vue.js frontend
│   ├── src/                   # Source code
│   │   ├── components/        # Reusable Vue components
│   │   │   ├── ChatInterface.vue # Main chat interface
│   │   │   ├── ToolSelector.vue  # Tool selection component
│   │   │   └── ...            # Other UI components
│   │   ├── pages/             # Vue page components
│   │   ├── services/          # Frontend services
│   │   │   └── api.ts         # API client for backend communication
│   │   └── ...                # Other frontend code
│   └── ...                    # Configuration files
│
├── .env.example               # Example environment file
├── README.md                  # This file
└── ...                        # Other project files (e.g., .gitignore)
```

## Setup Instructions

### Prerequisites

- Python 3.9+ for the backend
- Node.js 16+ for the frontend
- OpenAI API key

### Backend Setup

1. Clone the repository:
```bash
git clone https://github.com/yourusername/success_agents.git
cd success_agents
```

2. Create and activate a virtual environment:
```bash
cd agent-server
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate
```

3. Install backend dependencies:
```bash
pip install -r requirements.txt
```

4. Create a `.env` file in the agent-server directory (copy from `.env.example`):
```
OPENAI_API_KEY=your_api_key_here
# Add other environment variables as needed (e.g., Salesforce credentials)
```

5. Start the backend server:
```bash
python main.py
```

The server will run on http://localhost:8000 by default.

### Frontend Setup

1. Navigate to the web-app directory:
```bash
cd ../web-app # Assuming you are in agent-server
```

2. Install frontend dependencies:
```bash
npm install
```

3. Start the frontend development server:
```bash
npm run dev
```

The frontend will be available at http://localhost:5173 by default.

## Available Tools

The system comes with several pre-built tools:

- **Calculator**: Perform arithmetic operations
- **Web Search**: Search the web for real-time information
- **Weather**: Get weather information for locations
- **Salesforce Tools**:
  - **Account Summary**: Generate comprehensive account summaries
  - **Account Notes**: Add and retrieve notes for Salesforce accounts
  - **Rep Business Summary**: Comprehensive overview of a sales rep's book of business
  - **SOQL Query**: Execute SOQL queries against Salesforce
  - **SOSL Search**: Perform SOSL searches in Salesforce
  - **Record Operations**: Create, read, update, and delete Salesforce records
  - **Bulk API**: Execute bulk operations for large datasets
  - **Metadata API**: Access and manipulate Salesforce metadata
  - **Tooling API**: Execute Tooling API requests
  - **REST API**: Make direct REST API calls to Salesforce
- **Data Processing**:
  - **Text to Structured Data**: Convert unstructured text to structured JSON based on specified fields

## Creating Custom Tools

The Success Agents framework makes it easy to create and register new tools. Tools are functions that perform specific tasks and can be called by the agent during execution.

### Tool Creation Process

1. **Choose the right location**: 
   - For general-purpose tools: create a new Python file in `agent-server/tools/`
   - For domain-specific tools: create a subdirectory (e.g., `tools/my_domain/`) with an `__init__.py` file

2. **Define your tool function**:
   - Tools are async functions decorated with the `@tool` decorator
   - Provide proper type hints for all parameters and return values
   - Include a detailed docstring that explains what the tool does, its parameters, and return value

3. **Register the tool**:
   - The `@tool` decorator automatically registers the function as a tool
   - Specify which agent(s) can use this tool
   - Provide metadata like name, description, tags, and group

### Basic Tool Example

Here's a complete example of a simple tool that generates a greeting message:

```python
# File: agent-server/tools/greeting.py
from framework.decorators import tool
from typing import Dict, str
from core import master_agent  # Import the master agent instance

@tool(
    agent=master_agent,  # Use the actual master_agent instance
    name="generate_greeting",  # Name shown to the agent/user
    description="Generates a personalized greeting message",
    tags=["text", "utility"],
    group="Text Generation"
)
async def generate_greeting(name: str, formal: bool = False) -> Dict[str, str]:
    """
    Generates a personalized greeting message.
    
    Args:
        name: The name of the person to greet
        formal: Whether to use a formal greeting style (default: False)
        
    Returns:
        Dict containing the greeting message
    """
    if formal:
        greeting = f"Good day, {name}. It's a pleasure to meet you."
    else:
        greeting = f"Hi {name}! Great to see you!"
        
    return {"greeting": greeting}
```

### Advanced Tool Example with Error Handling

For more complex tools, you might need error handling, validation, or integration with external services:

```python
# File: agent-server/tools/data_processing.py
from framework.decorators import tool
from framework.base_tool import ToolError
from typing import Dict, List, Any, Optional
from core import master_agent  # Import the master agent instance
import aiohttp
import json

@tool(
    agent=master_agent,  # Use the actual master_agent instance
    name="fetch_and_process_data",
    description="Fetches data from an API and processes it",
    tags=["data", "api"],
    group="Data Processing"
)
async def fetch_and_process_data(
    api_url: str,
    fields: List[str],
    filter_condition: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """
    Fetches data from an API endpoint and processes it by filtering and selecting fields.
    
    Args:
        api_url: The URL to fetch data from
        fields: List of fields to include in the result
        filter_condition: Optional dictionary of field/value pairs to filter by
        
    Returns:
        Dict containing processed data or error information
    """
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(api_url, timeout=10) as response:
                if response.status != 200:
                    return ToolError(
                        tool_name="fetch_and_process_data",
                        error_type="EXECUTION",
                        message=f"API request failed with status {response.status}",
                        inputs={"api_url": api_url, "fields": fields, "filter_condition": filter_condition}
                    )
                
                data = await response.json()
                
        # Process the data
        result = []
        for item in data:
            # Apply filter if provided
            if filter_condition:
                skip = False
                for key, value in filter_condition.items():
                    if item.get(key) != value:
                        skip = True
                        break
                if skip:
                    continue
            
            # Select only requested fields
            filtered_item = {field: item.get(field) for field in fields if field in item}
            result.append(filtered_item)
                
        return {
            "status": "success",
            "count": len(result),
            "data": result
        }
    except aiohttp.ClientError as e:
        return ToolError(
            tool_name="fetch_and_process_data",
            error_type="EXECUTION",
            message=f"Connection error: {str(e)}",
            inputs={"api_url": api_url, "fields": fields, "filter_condition": filter_condition}
        )
    except Exception as e:
        return ToolError(
            tool_name="fetch_and_process_data",
            error_type="EXECUTION",
            message=f"Unexpected error: {str(e)}",
            inputs={"api_url": api_url, "fields": fields, "filter_condition": filter_condition}
        )
```

## Response Streaming

The Success Agents framework automatically handles streaming for agent responses and tool execution. When you set `stream=true` in your API request, the server will stream the following:

1. **Text generation**: Character by character streaming of the agent's text response
2. **Tool calls**: Notifications when a tool is called, including tool name and parameters
3. **Tool results**: Results returned by tools as they complete
4. **Final response**: Complete composed response after tool usage

This streaming functionality is built into the framework and doesn't require any special handling in your tool implementations. All tools automatically work with the streaming system regardless of whether they're designed for streaming or not.

## Creating Custom Agents

Agents are intelligent entities that can use tools to accomplish tasks. The Success Agents framework allows you to create specialized agents for specific domains.

### Agent Creation Process

1. **Choose the right location**:
   - Create a new Python file in `agent-server/agents/` directory
   - The file name should reflect the agent's purpose (e.g., `data_processing_agent.py`)

2. **Define your agent class**:
   - Agents are classes that inherit from `BaseAgent`
   - Use the `@agent` decorator to provide metadata
   - Use the `@register_agent` decorator to register with the master agent

3. **Implement agent functionality**:
   - Override necessary methods from `BaseAgent`
   - Register tools specific to this agent
   - Implement agent-specific logic

### Barebones Agent Example

Here's a simple example of an agent that just wraps existing tools:

```python
# File: agent-server/agents/search_agent.py
from framework.decorators import agent, register_agent
from framework.base_agent import BaseAgent
from core import master_agent
# Import pre-existing tools
from tools.search_web import search_web
from tools.weather import get_weather

@register_agent(master_agent)
@agent(
    name="SearchAgent",
    description="Agent specialized in searching for information",
    system_prompt="You are a helpful search assistant. Use search tools to find information for users."
)
class SearchAgent(BaseAgent):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # Register pre-existing tools
        self._register_agent_tools()
    
    def _register_agent_tools(self):
        """Register existing tools with this agent."""
        # We can register tools that were decorated with @tool elsewhere
        self.register_tool(search_web)
        self.register_tool(get_weather)
        # No need to implement new tools if existing ones meet the requirements
```

This minimal agent simply wraps existing tools like `search_web` and `get_weather` that have already been implemented and decorated elsewhere, making them available through a specialized agent with a focused purpose.

### Agent with Custom Tool Methods

Here's a complete example of an agent that implements its own tool methods:

```python
# File: agent-server/agents/data_processing_agent.py
from framework.decorators import agent, register_agent, tool
from framework.base_agent import BaseAgent
from core import master_agent
from typing import Dict, List, Any, Optional

@register_agent(master_agent)  # Register with the master agent
@agent(
    name="DataProcessingAgent",
    description="Specialized agent for data processing and analysis"
)
class DataProcessingAgent(BaseAgent):
    def __init__(self, **kwargs):
        # The agent decorator already provides the name and other configuration
        super().__init__(**kwargs)
        # Register tools specific to this agent
        self._register_agent_tools()
    
    @tool()  # Tools can be methods on the agent class
    async def analyze_data(self, data: List[Dict[str, Any]]) -> Dict[str, Any]:
        """
        Analyzes a dataset and returns basic statistics.
        
        Args:
            data: List of dictionaries containing data to analyze
            
        Returns:
            Dictionary with analysis results
        """
        # Simple analysis example
        if not data:
            return {"error": "Empty dataset provided"}
            
        # Count records
        count = len(data)
        
        # Extract all keys (fields) present in the data
        all_fields = set()
        for item in data:
            all_fields.update(item.keys())
            
        # Calculate some basic stats for numeric fields
        numeric_stats = {}
        for field in all_fields:
            values = [item.get(field) for item in data if field in item]
            numeric_values = [v for v in values if isinstance(v, (int, float))]
            
            if numeric_values:
                numeric_stats[field] = {
                    "count": len(numeric_values),
                    "min": min(numeric_values),
                    "max": max(numeric_values),
                    "avg": sum(numeric_values) / len(numeric_values)
                }
        
        return {
            "record_count": count,
            "fields": list(all_fields),
            "numeric_stats": numeric_stats
        }
    
    @tool()
    async def filter_data(
        self, 
        data: List[Dict[str, Any]], 
        conditions: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Filters a dataset based on specified conditions.
        
        Args:
            data: List of dictionaries containing data to filter
            conditions: Dictionary with field:value pairs to filter by
            
        Returns:
            Dictionary with filtered results
        """
        if not data:
            return {"filtered_count": 0, "data": []}
            
        filtered_data = []
        for item in data:
            match = True
            for field, value in conditions.items():
                if field not in item or item[field] != value:
                    match = False
                    break
            if match:
                filtered_data.append(item)
                
        return {
            "original_count": len(data),
            "filtered_count": len(filtered_data),
            "data": filtered_data
        }
    
    def _register_agent_tools(self):
        """Register all tools for this agent."""
        # Note: With @tool() decorator, manual registration is not needed
        # The decorator automatically registers these methods as tools
        # No additional code is needed here for the decorated methods
        
        # You can register external tools here if needed
        pass

### Hybrid Agent Example

Here's an example of an agent that both uses existing tools and implements custom tools:

```python
# File: agent-server/agents/customer_support_agent.py
from framework.decorators import agent, register_agent, tool
from framework.base_agent import BaseAgent
from core import master_agent
from typing import Dict, List, Any, Optional
import re
from datetime import datetime
# Import existing knowledge base search tool
from tools.kb_search import search_knowledge_base

@register_agent(master_agent)
@agent(
    name="CustomerSupportAgent",
    description="Specialized agent for handling customer support requests",
    system_prompt="""You are a helpful customer support assistant. 
        Your goal is to help customers solve their problems efficiently and professionally.
        Always be polite, empathetic, and solution-oriented.""",
    llm_config={"model": "gpt-4o", "temperature": 0.7}
)
class CustomerSupportAgent(BaseAgent):
    def __init__(self, **kwargs):
        # The agent decorator provides name, system_prompt, and llm_config
        super().__init__(**kwargs)
        self._register_agent_tools()
        
        # Agent-specific state
        self.ticket_counter = 0
        self.open_tickets = {}
    
    @tool()  # This tool is automatically registered with the agent
    async def create_support_ticket(
        self, 
        customer_name: str, 
        email: str, 
        issue_description: str, 
        priority: str = "medium"
    ) -> Dict[str, Any]:
        """
        Creates a new customer support ticket.
        
        Args:
            customer_name: Name of the customer
            email: Customer's email address
            issue_description: Description of the issue
            priority: Priority level (low, medium, high)
            
        Returns:
            Dictionary with ticket information
        """
        # Validate priority
        if priority not in ["low", "medium", "high"]:
            priority = "medium"
            
        # Validate email format
        if not re.match(r"[^@]+@[^@]+\.[^@]+", email):
            return {
                "status": "error",
                "message": "Invalid email format"
            }
            
        # Create ticket
        self.ticket_counter += 1
        ticket_id = f"TICKET-{self.ticket_counter:04d}"
        
        ticket = {
            "ticket_id": ticket_id,
            "customer_name": customer_name,
            "email": email,
            "issue_description": issue_description,
            "priority": priority,
            "status": "open",
            "created_at": datetime.now().isoformat()
        }
        
        self.open_tickets[ticket_id] = ticket
        
        return {
            "status": "success",
            "message": "Support ticket created successfully",
            "ticket": ticket
        }
    
    @tool()  # This tool is automatically registered with the agent
    async def get_ticket_status(self, ticket_id: str) -> Dict[str, Any]:
        """
        Retrieves the status of a support ticket.
        
        Args:
            ticket_id: The ID of the ticket to check
            
        Returns:
            Dictionary with ticket status information
        """
        if ticket_id not in self.open_tickets:
            return {
                "status": "error",
                "message": f"Ticket {ticket_id} not found"
            }
            
        return {
            "status": "success",
            "ticket": self.open_tickets[ticket_id]
        }
    
    # Override the prepare_prompt method to add specialized prompt engineering
    async def prepare_prompt(self, message: str, history: Optional[List[Dict]] = None) -> Dict[str, Any]:
        prompt_data = await super().prepare_prompt(message, history)
        
        # Add a customized instruction for this agent
        if not history or len(history) <= 1:
            # This is a new conversation - add an intro message
            prompt_data["messages"].insert(1, {
                "role": "assistant",
                "content": "Welcome to customer support! I'm here to help you with any issues you're experiencing. How can I assist you today?"
            })
            
        # Extract potential ticket numbers from user message
        ticket_matches = re.findall(r"TICKET-\d{4}", message)
        if ticket_matches:
            # User mentioned a ticket - add context about it
            for ticket_id in ticket_matches:
                if ticket_id in self.open_tickets:
                    # Add ticket info to the prompt
                    ticket_info = f"Referenced ticket {ticket_id} info: {self.open_tickets[ticket_id]}"
                    prompt_data["messages"].insert(1, {
                        "role": "system",
                        "content": ticket_info
                    })
        
        return prompt_data
    
    def _register_agent_tools(self):
        """Register external tools with this agent."""
        # Only need to register tools that are defined elsewhere
        # Methods decorated with @tool() are automatically registered
        self.register_tool(search_knowledge_base)
```

### Agent with External API Integrations

Here's an example of an agent that integrates with external APIs:

```python
# File: agent-server/agents/weather_agent.py
from framework.decorators import agent, register_agent, tool
from framework.base_agent import BaseAgent
from core import master_agent
from typing import Dict, List, Any, Optional
import aiohttp
import os

@register_agent(master_agent)
@agent(
    name="WeatherAgent",
    description="Agent for retrieving and analyzing weather information",
    llm_config={"model": "gpt-4o-mini", "temperature": 0.2}
)
class WeatherAgent(BaseAgent):
    def __init__(self, **kwargs):
        # The agent decorator provides name and llm_config
        super().__init__(**kwargs)
        
        # Get API key from environment variable
        self.api_key = os.getenv("WEATHER_API_KEY")
        self.base_url = "https://api.weatherapi.com/v1"
        
    @tool()  # Tool is automatically registered with the agent
    async def get_current_weather(self, location: str) -> Dict[str, Any]:
        """
        Gets the current weather conditions for a location.
        
        Args:
            location: The location to get weather for (city name, postal code, etc.)
            
        Returns:
            Dictionary with current weather information
        """
        if not self.api_key:
            return {"error": "Weather API key not configured"}
            
        try:
            url = f"{self.base_url}/current.json"
            params = {
                "key": self.api_key,
                "q": location,
                "aqi": "no"
            }
            
            async with aiohttp.ClientSession() as session:
                async with session.get(url, params=params) as response:
                    if response.status != 200:
                        return {
                            "error": f"API returned status code {response.status}",
                            "message": await response.text()
                        }
                        
                    data = await response.json()
                    
            # Format the response to simplify for the agent
            weather = {
                "location": {
                    "name": data["location"]["name"],
                    "region": data["location"]["region"],
                    "country": data["location"]["country"],
                    "lat": data["location"]["lat"],
                    "lon": data["location"]["lon"],
                    "localtime": data["location"]["localtime"]
                },
                "current": {
                    "temp_c": data["current"]["temp_c"],
                    "temp_f": data["current"]["temp_f"],
                    "condition": data["current"]["condition"]["text"],
                    "wind_kph": data["current"]["wind_kph"],
                    "wind_dir": data["current"]["wind_dir"],
                    "humidity": data["current"]["humidity"],
                    "uv": data["current"]["uv"]
                }
            }
            
            return weather
        except Exception as e:
            return {"error": f"Failed to fetch weather data: {str(e)}"}
    
    @tool()  # Tool is automatically registered with the agent
    async def get_forecast(self, location: str, days: int = 3) -> Dict[str, Any]:
        """
        Gets a weather forecast for a location.
        
        Args:
            location: The location to get forecast for
            days: Number of days to forecast (1-10)
            
        Returns:
            Dictionary with forecast information
        """
        if not self.api_key:
            return {"error": "Weather API key not configured"}
            
        # Validate days parameter
        days = max(1, min(10, days))  # Ensure between 1 and 10
            
        try:
            url = f"{self.base_url}/forecast.json"
            params = {
                "key": self.api_key,
                "q": location,
                "days": days,
                "aqi": "no",
                "alerts": "no"
            }
            
            async with aiohttp.ClientSession() as session:
                async with session.get(url, params=params) as response:
                    if response.status != 200:
                        return {
                            "error": f"API returned status code {response.status}",
                            "message": await response.text()
                        }
                        
                    data = await response.json()
            
            # Format the forecast data
            forecast = {
                "location": data["location"]["name"],
                "country": data["location"]["country"],
                "days": []
            }
            
            for day in data["forecast"]["forecastday"]:
                forecast_day = {
                    "date": day["date"],
                    "max_temp_c": day["day"]["maxtemp_c"],
                    "min_temp_c": day["day"]["mintemp_c"],
                    "condition": day["day"]["condition"]["text"],
                    "chance_of_rain": day["day"]["daily_chance_of_rain"],
                    "sunrise": day["astro"]["sunrise"],
                    "sunset": day["astro"]["sunset"]
                }
                forecast["days"].append(forecast_day)
                
            return forecast
        except Exception as e:
            return {"error": f"Failed to fetch forecast data: {str(e)}"}
```

## API Endpoints

- `GET /tools`: List all available tools and their metadata
- `POST /agent`: Interact with the agent using a message, history, and optional tool selection. Supports streaming.

## Testing

The project includes a comprehensive test suite using `pytest`.

### Running Tests

1. Navigate to the `agent-server` directory.
2. Run the test script:

```bash
cd agent-server
python run_tests.py
```

Or run individual tests using pytest:

```bash
cd agent-server
python -m pytest -xvs test_framework.py::test_tool_decorator_captures_metadata
```

## Development

The project uses:

- **Backend**: FastAPI with async support, Pydantic
- **Frontend**: Vue.js with TypeScript, Tailwind CSS, and Vite
- **AI Integration**: OpenAI's Chat Completions API with function calling

## License

This software is proprietary and confidential. Unauthorized copying, transfer, or reproduction of the contents of this software, via any medium, is strictly prohibited. 