# AgentFlow

A powerful agent-based system that combines OpenAI's GPT models with custom tools for enhanced functionality.

## Features

- OpenAI GPT integration with function calling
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

- `main.py`: Backend server implementation
- `tools/`: Custom tool implementations
  - `calculator.py`: Basic arithmetic operations
  - `weather.py`: Weather information service
- `src/`: Frontend Vue.js application
  - `components/`: Vue components
  - `services/`: API services
  - `types/`: TypeScript type definitions
  - `stores/`: Pinia stores

## Contributing

1. Fork the repository
2. Create your feature branch (`git checkout -b feature/amazing-feature`)
3. Commit your changes (`git commit -m 'Add some amazing feature'`)
4. Push to the branch (`git push origin feature/amazing-feature`)
5. Open a Pull Request

## License

This project is licensed under the MIT License - see the LICENSE file for details. 