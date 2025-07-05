# Knowledge Base Testing Suite

This directory contains comprehensive tests for the knowledge base functionality in AgentFlow.

## Directory Structure

```
knowledge_base/
├── unit/                                  # Unit tests for individual components
│   ├── test_knowledge_base_fundamentals.ipynb  # Core KB functionality
│   ├── test_search_features.ipynb        # Search feature isolation tests
│   └── test_vector_operations.ipynb      # Vector DB and embedding tests
├── integration/                           # End-to-end integration tests
│   ├── test_agent_kb_integration.ipynb   # Agent + KB integration
│   └── test_kb_workflow.ipynb            # Complete KB workflows
├── api/                                   # API endpoint testing
│   ├── test_kb_endpoints.ipynb           # REST API testing
│   └── test_kb_crud_api.ipynb            # CRUD operations via API
└── performance/                           # Performance and caching tests
    ├── test_kb_performance.ipynb         # Speed and memory tests
    └── test_kb_caching.ipynb             # Caching behavior tests
```

## Test Categories

### 🏗️ Unit Tests (`unit/`)
- **Individual component testing**
- Direct class instantiation and method calls
- No external dependencies
- Fast execution
- Isolated functionality

### 🔄 Integration Tests (`integration/`)  
- **End-to-end workflows**
- Multiple components working together
- Agent integration
- Real-world scenarios
- Cross-system validation

### 🌐 API Tests (`api/`)
- **REST endpoint testing**
- HTTP request/response validation
- Authentication and authorization
- Error handling
- API contract verification

### 📊 Performance Tests (`performance/`)
- **Speed and efficiency**
- Memory usage optimization
- Caching behavior
- Large document handling
- Concurrent operations

## Getting Started

### 1. Run Core Functionality Tests

Start with the fundamentals notebook:

```bash
cd agentflow/tests/knowledge_base/unit/
jupyter notebook test_knowledge_base_fundamentals.ipynb
```

### 2. API Testing

Test the REST endpoints:

```bash
cd agentflow/tests/knowledge_base/api/
jupyter notebook test_kb_endpoints.ipynb
```

### 3. Integration Testing

Test with real agents:

```bash
cd agentflow/tests/knowledge_base/integration/
jupyter notebook test_agent_kb_integration.ipynb
```

## Test Data

Sample documents are located in:
- `agentflow/tests/fixtures/sample_documents/`
- `sample1.txt` - Machine learning content
- `sample2.md` - API documentation
- `sample3.txt` - Customer support guidelines

## Key Features Tested

### Core Functionality
- ✅ KB creation and registration
- ✅ CRUD operations
- ✅ Search functionality
- ✅ Stats and metadata
- ✅ Developer experience

### Search Features
- ✅ Semantic search
- ✅ Keyword search
- ✅ Hybrid search
- ✅ Query rewriting
- ✅ Query expansion
- ✅ HyDE (Hypothetical Document Embeddings)
- ✅ Surrounding chunks
- ✅ Metadata filtering

### Advanced Features
- ✅ Reranking
- ✅ Caching
- ✅ Batch operations
- ✅ Multiple vector DB backends
- ✅ Different embedding models

## Running Tests

### Prerequisites
```bash
# Install dependencies
pip install -r agentflow/config/requirements.txt

# Start backend server (for API tests)
cd agentflow/agent-server
python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

### Test Execution
```bash
# Run individual notebook tests
jupyter notebook test_knowledge_base_fundamentals.ipynb

# Run all tests (when test runner is available)
python -m pytest agentflow/tests/knowledge_base/
```

## Test Results

Each test notebook includes:
- ✅ **Pass/Fail tracking**
- ⏱️ **Execution timing**
- 📊 **Performance metrics**
- 🔍 **Error details**
- 📝 **Summary reporting**

## Next Steps

1. **Expand test coverage** - Add more edge cases and scenarios
2. **Automate test execution** - CI/CD integration
3. **Performance benchmarking** - Baseline performance metrics
4. **Load testing** - High-volume document processing
5. **Integration with monitoring** - Real-time test health

## Contributing

When adding new tests:
1. Place in appropriate category directory
2. Use descriptive names and documentation
3. Include cleanup procedures
4. Add to this README
5. Follow existing test patterns

## Support

For test-related issues:
- Check the test logs and error messages
- Review sample data and fixtures
- Verify environment setup
- Check backend server status (for API tests) 