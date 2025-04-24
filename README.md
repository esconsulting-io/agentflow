# Success Agents

A powerful agent-based system that combines OpenAI's GPT models with custom tools for enhanced functionality.

## Features

- OpenAI GPT integration with function calling
- Automatic tool discovery and loading
- Extensible tool system
- Modern Vue.js frontend with TypeScript
- Tool selection and management interface
- CORS-enabled API for seamless frontend-backend communication

## Project Structure

- `agent-server/`: FastAPI backend
  - `main.py`: Server implementation with automatic tool loading and CORS support
  - `tools/`: Custom tool implementations (automatically loaded)
  - `services/`: Core service implementations
  - `error_handling.py`: Error handling utilities
  - `prompts.py`: Prompt templates

- `web-app/`: Vue.js frontend
  - `src/`: Source code
    - `pages/`: Vue page components
    - `components/`: Reusable Vue components
  - `vite.config.ts`: Vite configuration
  - `tsconfig.json`: TypeScript configuration
  - `tailwind.config.js`: Tailwind CSS configuration

## Setup

1. Clone the repository:
```bash
git clone https://github.com/yourusername/success_agents.git
cd success_agents
```

2. Install backend dependencies:
```bash
cd agent-server
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate
pip install -r requirements.txt
```

3. Install frontend dependencies:
```bash
cd web-app
npm install
```

4. Create a `.env` file in the agent-server directory with your OpenAI API key:
```
OPENAI_API_KEY=your_api_key_here
```

5. Start the backend server:
```bash
cd agent-server
python main.py
```

6. Start the frontend development server:
```bash
cd web-app
npm run dev
```

## Available Tools

The system includes various tools:
- Calculator: Basic arithmetic operations
- Account Summary: Generate comprehensive account summaries
- Salesforce Tools: Various Salesforce operations
- Weather Information: Get weather data for locations
- Web Search: Search the web for real-time information

## Adding New Tools

To add a new tool:

1. Create a new Python file in the `agent-server/tools/` directory
2. Implement your tool following the existing tool patterns
3. The server will automatically discover and load your tool on startup

## Development

- Backend: FastAPI with automatic tool loading and CORS support
- Frontend: Vue.js with TypeScript, Tailwind CSS, and Vite
- API: RESTful endpoints for tool discovery and execution

## License

This software is proprietary and confidential. Unauthorized copying, transfer, or reproduction of the contents of this software, via any medium, is strictly prohibited. 