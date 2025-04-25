# Agent Server

The backend server for the Success Agents system, powered by FastAPI and OpenAI's GPT models.

## Overview

This server provides API endpoints for:
- Listing available tools
- Executing individual tools
- Interacting with an AI agent that can use tools

## Setup

1. Create and activate a virtual environment:
```bash
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate
```

2. Install dependencies:
```bash
pip install -r requirements.txt
```

3. Create a `.env` file with your OpenAI API key:
```
OPENAI_API_KEY=your_api_key_here
```

4. Start the server:
```bash
python main.py
```

The server will run on http://localhost:8000.

## Running Tests

This directory includes a test suite that covers various usage scenarios.

### Test Coverage

The tests currently cover:
- Listing available tools
- Non-streaming, non-tool call with no history
- Non-streaming, non-tool call with history
- Non-streaming, tool call
- Streaming endpoint validation

Note: Due to limitations in the FastAPI TestClient, the streaming tests only verify that the endpoints exist and return a streaming response, but don't fully validate the stream content.

### Running the Tests

To run all tests:
```bash
python run_tests.py
```

To run a specific test:
```bash
python -m pytest -xvs test_agent.py::test_non_streaming_no_tools_no_history
```

To run just the streaming tests:
```bash
python -m pytest -xvs test_agent.py::test_streaming_endpoint_exists test_agent.py::test_streaming_with_tools_endpoint_exists
```

### Test Requirements

The test suite requires pytest and other dependencies listed in `test_requirements.txt`. These will be automatically installed when running `run_tests.py`.

## API Endpoints

- `GET /tools`: List all available tools and their metadata
- `POST /tools/{tool_name}`: Execute a specific tool with parameters
- `POST /agent`: Interact with the agent using a message, history, and optional tool selection
  - Parameters:
    - `message`: User's message
    - `enabled_tools`: List of tool names to enable
    - `history`: List of previous messages
    - `stream`: Boolean indicating whether to use streaming (SSE) response

## Project Structure

```
├── main.py                # Server implementation with tool loading and endpoints
├── services/              # Core service implementations
│   ├── openai_agent.py    # OpenAI integration for agent functionality
│   └── tool_loader.py     # Tool loading utilities
├── tools/                 # Custom tool implementations
│   ├── calculator.py      # Basic arithmetic operations
│   ├── search_web.py      # Web search functionality
│   ├── account_summary.py # Account summary generator
│   ├── salesforce_client.py # Salesforce integration
│   ├── weather.py         # Weather information retrieval
│   └── salesforce/        # Additional Salesforce tools
├── error_handling.py      # Error handling utilities
├── prompts.py             # Prompt templates for agent interactions
├── test_agent.py          # Test suite for the agent server
├── test_requirements.txt  # Test dependencies
└── run_tests.py           # Script to run tests
```

## Note on Salesforce Integration

The Salesforce integration requires valid credentials. Tests will show a warning about missing Salesforce credentials, but this won't affect the other tests.

## Streaming Responses

The agent supports streaming responses using Server-Sent Events (SSE):

1. Set `stream: true` in your request to enable streaming
2. The response will be streamed as SSE events with the format: `data: {"content": "..."}` 
3. When using tool calls, you'll also receive tool call events

### Handling Streaming in Client Code

```javascript
// Example JavaScript client code
async function streamResponse(message) {
  const response = await fetch('/agent', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      message,
      stream: true,
      enabled_tools: ['calculator', 'weather']
    })
  });

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    
    const text = decoder.decode(value);
    // Process SSE data lines
    const lines = text.split('\n');
    for (const line of lines) {
      if (line.startsWith('data: ')) {
        try {
          const data = JSON.parse(line.substring(6));
          if (data.content) {
            console.log('Content:', data.content);
          }
          // Handle tool calls if present
          if (data.tool_calls) {
            console.log('Tool calls:', data.tool_calls);
          }
        } catch (e) {
          console.error('Error parsing SSE data:', e);
        }
      }
    }
  }
} 