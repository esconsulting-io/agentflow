# AgentFlow

A powerful agent-based system that combines OpenAI's GPT models with custom tools for enhanced functionality.

## Features

- OpenAI GPT integration with function calling
- Automatic tool discovery and loading
- Extensible tool system
- Real-time chat interface
- Tool result visualization
- Conversation history support

## Setup

1. Clone the repository:
```bash
git clone https://github.com/SynclyUS/agentflow.git
cd agentflow
```

2. Install backend dependencies:
```bash
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate
pip install -r requirements.txt
```

3. Install frontend dependencies:
```bash
cd frontend
npm install
```

4. Create a `.env` file in the root directory with your OpenAI API key:
```
OPENAI_API_KEY=your_api_key_here
```

5. Start the backend server:
```bash
python main.py
```

6. Start the frontend development server:
```bash
cd frontend
npm run dev
```

## Project Structure

- `main.py`: FastAPI server implementation with automatic tool loading
- `services/`: Core service implementations
  - `openai_agent.py`: OpenAI agent interaction logic
- `tools/`: Custom tool implementations (automatically loaded)
  - `calculator.py`: Basic arithmetic operations
  - `weather.py`: Weather information service
- `src/`: Frontend Vue.js application
  - `components/`: Vue components
  - `services/`: API services
  - `types/`: TypeScript type definitions
  - `stores/`: Pinia stores

## Adding New Tools

To add a new tool:

1. Create a new Python file in the `tools/` directory
2. Implement your tool following the existing tool patterns
3. The server will automatically discover and load your tool on startup

## Proprietary Notice

This software is proprietary and confidential. Unauthorized copying, transfer, or reproduction of the contents of this software, via any medium, is strictly prohibited. All rights reserved by SynclyUS. 