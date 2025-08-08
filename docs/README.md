# AgentFlow API Documentation System

This directory contains the comprehensive documentation system for the AgentFlow API, featuring multiple documentation interfaces and automated generation workflows.

## 🎯 Features

- **📚 Multiple Documentation Interfaces**: Swagger UI, ReDoc, Scalar, Elements, RapiDoc
- **🤖 Automated Generation**: Automatic OpenAPI spec generation from FastAPI code
- **🔄 CI/CD Integration**: GitHub Actions workflow for automatic deployment
- **📝 Static Documentation**: MkDocs-powered comprehensive documentation site
- **📋 Export Formats**: JSON, Markdown, Postman Collection, HTML
- **🎨 Customizable Themes**: Multiple styling options for different preferences

## 📁 Directory Structure

```
docs/
├── README.md                    # This file
├── api_docs.py                  # Enhanced documentation routes
├── generated/                   # Auto-generated documentation files
│   ├── index.html              # Documentation overview page
│   ├── openapi.json            # OpenAPI specification
│   ├── api_documentation.md    # Comprehensive Markdown docs
│   ├── postman_collection.json # Postman collection for testing
│   ├── swagger.html            # Static Swagger UI
│   ├── redoc.html              # Static ReDoc
│   ├── scalar.html             # Static Scalar
│   ├── elements.html           # Static Elements
│   └── rapidoc.html            # Static RapiDoc
├── api/                        # API reference documentation
├── getting-started/            # Getting started guides
├── guides/                     # Comprehensive guides
├── examples/                   # Code examples
├── sdks/                       # SDK documentation
├── stylesheets/                # Custom CSS
├── javascripts/                # Custom JavaScript
└── overrides/                  # MkDocs theme overrides
```

## 🚀 Quick Start

### 1. Setup Documentation System

```bash
# Run the setup script (installs dependencies and creates structure)
python scripts/setup_docs.py
```

### 2. Start the FastAPI Server

```bash
# Start the server to access interactive documentation
python main.py
```

### 3. Access Documentation

Once the server is running, visit:

- **[Overview Page](http://localhost:8000/docs/overview)** - All documentation options
- **[Swagger UI](http://localhost:8000/docs)** - Default interactive documentation
- **[Enhanced Swagger](http://localhost:8000/docs/swagger)** - Customized Swagger UI
- **[ReDoc](http://localhost:8000/docs/redoc)** - Clean, responsive documentation
- **[Scalar](http://localhost:8000/docs/scalar)** - Modern, beautiful interface
- **[Elements](http://localhost:8000/docs/elements)** - Comprehensive platform
- **[RapiDoc](http://localhost:8000/docs/rapidoc)** - Feature-rich documentation

### 4. Generate Static Documentation

```bash
# Generate all documentation formats
python scripts/generate_docs.py

# Generated files will be in docs/generated/
```

### 5. Start MkDocs Development Server

```bash
# Start comprehensive documentation site
mkdocs serve

# Visit http://localhost:8001
```

## 📚 Documentation Interfaces

### Swagger UI (Default)
- **URL**: `/docs`
- **Features**: Interactive testing, request/response examples, schema validation
- **Best for**: API testing and exploration

### Enhanced Swagger UI
- **URL**: `/docs/swagger`
- **Features**: Customized UI, better organization, enhanced features
- **Best for**: Professional API documentation

### ReDoc
- **URL**: `/docs/redoc`
- **Features**: Clean interface, excellent navigation, print-friendly
- **Best for**: Reference documentation and offline reading

### Scalar
- **URL**: `/docs/scalar`
- **Features**: Modern design, fast performance, mobile responsive
- **Best for**: Modern web applications and mobile users

### Elements (Stoplight)
- **URL**: `/docs/elements`
- **Features**: Rich content support, advanced theming, mock servers
- **Best for**: Comprehensive API portals and enterprise use

### RapiDoc
- **URL**: `/docs/rapidoc`
- **Features**: Highly customizable, multiple themes, advanced filtering
- **Best for**: Customized documentation experiences

## 🔧 Customization

### Adding Custom Styles

1. Add CSS files to `docs/stylesheets/`
2. Update `mkdocs.yml` to include new stylesheets
3. Modify `docs/api_docs.py` for FastAPI route customization

### Modifying Documentation Content

1. Edit Markdown files in `docs/` subdirectories
2. Update `mkdocs.yml` navigation structure
3. Regenerate documentation with `python scripts/generate_docs.py`

### Custom Documentation Routes

Edit `docs/api_docs.py` to add new documentation interfaces or modify existing ones:

```python
@app.get("/docs/custom", response_class=HTMLResponse, include_in_schema=False)
async def get_custom_docs(request: Request):
    # Your custom documentation implementation
    pass
```

## 🤖 Automation

### GitHub Actions Workflow

The documentation system includes automated GitHub Actions workflows:

- **Trigger**: Push to main/agent-refactor branches or PR creation
- **Actions**: 
  - Generate all documentation formats
  - Validate OpenAPI specification
  - Deploy to GitHub Pages (on main branch)
  - Comment on PRs with documentation links

### Local Automation

```bash
# Generate all documentation
python scripts/generate_docs.py

# Setup complete system
python scripts/setup_docs.py

# Start development servers
python main.py &          # FastAPI server
mkdocs serve &           # MkDocs server
```

## 📋 Available Formats

### Interactive Documentation
- **Swagger UI**: Interactive API testing interface
- **ReDoc**: Clean, responsive documentation
- **Scalar**: Modern, beautiful API docs
- **Elements**: Comprehensive documentation platform
- **RapiDoc**: Feature-rich customizable docs

### Static Documentation
- **HTML Files**: Standalone documentation files
- **Markdown**: Comprehensive API documentation
- **JSON**: OpenAPI specification
- **Postman Collection**: Import for API testing

### Export Options
- **PDF**: Generate from MkDocs (requires plugins)
- **Word**: Convert from Markdown
- **Confluence**: Import Markdown files
- **GitHub Wiki**: Direct Markdown upload

## 🔍 Validation and Testing

The documentation system includes comprehensive validation:

### OpenAPI Specification Validation
```bash
# Automatic validation in generate_docs.py
python -c "
import json
with open('docs/generated/openapi.json', 'r') as f:
    spec = json.load(f)
# Validation logic here
"
```

### Documentation Accessibility Testing
```bash
# HTML validation and accessibility checks
# Included in GitHub Actions workflow
```

### Link Checking
```bash
# Check for broken links (can be added to CI/CD)
mkdocs build --strict
```

## 🚀 Deployment

### GitHub Pages (Automatic)
- Documentation automatically deployed to GitHub Pages on push to main
- Available at: `https://docs.agentflow.dev/api-docs/`

### Manual Deployment
```bash
# Build static site
mkdocs build

# Deploy to custom hosting
# Copy site/ directory to your web server
```

### Docker Deployment
```dockerfile
# Add to your Dockerfile
COPY docs/ /app/docs/
COPY mkdocs.yml /app/
RUN mkdocs build
```

## 🛠️ Troubleshooting

### Common Issues

1. **Missing Dependencies**
   ```bash
   pip install openapipages fastapi-code-samples mkdocs mkdocs-material mkdocs-swagger-ui-tag
   ```

2. **Import Errors**
   ```bash
   # Ensure you're in the correct directory
   cd agentflow
   python scripts/setup_docs.py
   ```

3. **Port Conflicts**
   ```bash
   # Change ports in mkdocs.yml or main.py if needed
   mkdocs serve --dev-addr 127.0.0.1:8002
   ```

4. **OpenAPI Generation Issues**
   ```bash
   # Check FastAPI app imports
   python -c "from main import app; print(app.openapi())"
   ```

### Debug Mode

Enable debug logging:
```bash
export LOG_LEVEL=DEBUG
python main.py
```

## 📞 Support

- **GitHub Issues**: [Report bugs or request features](https://github.com/SynclyUS/agentflow/issues)
- **Discussions**: [Community discussions](https://github.com/SynclyUS/agentflow/discussions)
- **Documentation**: [Full documentation site](https://docs.agentflow.dev)

## 🤝 Contributing

1. Fork the repository
2. Create a feature branch
3. Make your changes to documentation
4. Test with `python scripts/setup_docs.py`
5. Submit a pull request

### Documentation Standards

- Use clear, concise language
- Include code examples for all endpoints
- Provide both success and error response examples
- Keep OpenAPI descriptions under 200 characters
- Use consistent terminology throughout

## 📄 License

This documentation system is part of AgentFlow and is released under the MIT License. 

## Retrieval Controls and Defaults

Global defaults live in `config/search_defaults.yaml` under `global_search_defaults` and are applied across the app unless overridden:
- similarity_threshold: default semantic threshold
- top_k: default number of results
- context_window: surrounding chunks window
- search_type: semantic | keyword | hybrid
- enable_query_expansion, enable_hyde, enable_surrounding_chunks
- dynamic_threshold_percentile: optional Pxx semantic cutoff per query (null = disabled)
- mmr_lambda: diversification strength (0..1; 0.5 balanced)

The retrieval tool and KB API accept overrides for these settings. Agents can call the retrieval tool without specifying these options and will inherit sensible defaults. 