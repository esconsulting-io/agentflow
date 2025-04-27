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
│   │   └── salesforce/        # Salesforce integration tools
│   │       ├── __init__.py    # Makes 'salesforce' a tools package
│   │       ├── account_summary.py # Account summary generator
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
  - **Bulk Operations**: Execute SOQL queries and bulk operations
  - **Metadata Retrieval**: Access and manipulate Salesforce metadata

## Creating Custom Tools

To add a new tool to the system:

1. Create a new Python file in the `agent-server/tools/` directory
2. Use the `@tool` decorator from the framework package

Example:

```python
from framework.decorators import tool
from typing import Dict, Any

@tool(
    agent="MasterAgent",
    name="my_custom_tool", 
    description="Description of what your tool does",
    tags=["utility", "math"],
    group="Calculations"
)
async def my_custom_tool(param1: str, param2: int) -> Dict[str, Any]:
    """
    Description of what your tool does.
    
    Args:
        param1: Description of first parameter
        param2: Description of second parameter
        
    Returns:
        Dict containing the results
    """
    # Tool implementation
    result = {"result": f"Processed {param1} {param2} times"}
    return result
```

## Creating Custom Agents

To create a new specialized agent:

1. Create a new Python file in the `agent-server/agents/` directory
2. Use the `@agent` and `@register_agent` decorators from the framework package

Example:

```python
from framework.decorators import agent, register_agent
from framework.base_agent import BaseAgent
from core import master_agent

@register_agent(master_agent)
@agent(name="MySpecializedAgent")
class MySpecializedAgent(BaseAgent):
    def __init__(self, **kwargs):
        super().__init__(name=kwargs.get('name'))
        self._register_agent_tools()
        
    async def custom_tool(self, param: str) -> Dict[str, Any]:
        # Tool implementation
        return {"result": f"Processed {param}"}
        
    def _register_agent_tools(self):
        self.register_tool(self.custom_tool)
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