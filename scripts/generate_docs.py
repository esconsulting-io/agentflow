#!/usr/bin/env python3
"""
AgentFlow API Documentation Generator

This script automatically generates comprehensive API documentation
from the FastAPI application, including OpenAPI specs, static HTML,
and various documentation formats.
"""

import os
import sys
import json
import asyncio
import subprocess
from pathlib import Path
from typing import Dict, Any, Optional

# Add parent directory to path
sys.path.append(str(Path(__file__).parent.parent))

def setup_output_directory(output_dir: str = "docs/generated") -> Path:
    """Create output directory for generated documentation."""
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)
    return output_path

def generate_openapi_spec(app_module: str = "main:app", output_path: Path = None) -> Dict[str, Any]:
    """Generate OpenAPI specification from FastAPI app."""
    try:
        # Import the FastAPI app
        if app_module == "main:app":
            from main import app
        else:
            # Handle other module formats
            module_name, app_name = app_module.split(":")
            module = __import__(module_name)
            app = getattr(module, app_name)
        
        # Get OpenAPI schema
        openapi_schema = app.openapi()
        
        # Save to file if output path provided
        if output_path:
            spec_file = output_path / "openapi.json"
            with open(spec_file, 'w', encoding='utf-8') as f:
                json.dump(openapi_schema, f, indent=2, ensure_ascii=False)
            print(f"✅ OpenAPI spec saved to: {spec_file}")
        
        return openapi_schema
        
    except Exception as e:
        print(f"❌ Error generating OpenAPI spec: {e}")
        return {}

def generate_static_docs(openapi_spec: Dict[str, Any], output_path: Path):
    """Generate static HTML documentation files."""
    try:
        from openapipages import SwaggerUI, ReDoc, Scalar, Elements, RapiDoc
        
        # Create static HTML files for each documentation type
        docs_config = {
            "swagger": {
                "generator": SwaggerUI,
                "title": "AgentFlow API - Swagger UI",
                "filename": "swagger.html"
            },
            "redoc": {
                "generator": ReDoc,
                "title": "AgentFlow API - ReDoc",
                "filename": "redoc.html"
            },
            "scalar": {
                "generator": Scalar,
                "title": "AgentFlow API - Scalar",
                "filename": "scalar.html"
            },
            "elements": {
                "generator": Elements,
                "title": "AgentFlow API - Elements",
                "filename": "elements.html"
            },
            "rapidoc": {
                "generator": RapiDoc,
                "title": "AgentFlow API - RapiDoc",
                "filename": "rapidoc.html"
            }
        }
        
        # Generate each documentation type
        for doc_type, config in docs_config.items():
            try:
                generator = config["generator"]
                
                # Create the documentation HTML
                if doc_type == "swagger":
                    html_content = generator(
                        title=config["title"],
                        openapi_spec=openapi_spec,
                        swagger_ui_parameters={
                            "deepLinking": True,
                            "displayRequestDuration": True,
                            "docExpansion": "list",
                            "filter": True,
                            "showExtensions": True,
                            "tryItOutEnabled": True
                        }
                    ).render()
                elif doc_type == "redoc":
                    html_content = generator(
                        title=config["title"],
                        openapi_spec=openapi_spec,
                        redoc_options={
                            "hideDownloadButton": False,
                            "expandResponses": "200,201",
                            "requiredPropsFirst": True
                        }
                    ).render()
                elif doc_type == "scalar":
                    html_content = generator(
                        title=config["title"],
                        openapi_spec=openapi_spec,
                        scalar_options={
                            "theme": "default",
                            "layout": "modern"
                        }
                    ).render()
                else:
                    html_content = generator(
                        title=config["title"],
                        openapi_spec=openapi_spec
                    ).render()
                
                # Save to file
                doc_file = output_path / config["filename"]
                with open(doc_file, 'w', encoding='utf-8') as f:
                    f.write(html_content)
                
                print(f"✅ {config['title']} saved to: {doc_file}")
                
            except Exception as e:
                print(f"❌ Error generating {doc_type}: {e}")
        
    except ImportError:
        print("❌ openapipages not installed. Install with: pip install openapipages")

def generate_markdown_docs(openapi_spec: Dict[str, Any], output_path: Path):
    """Generate Markdown documentation from OpenAPI spec."""
    try:
        # Create a comprehensive markdown file
        md_content = generate_api_markdown(openapi_spec)
        
        md_file = output_path / "api_documentation.md"
        with open(md_file, 'w', encoding='utf-8') as f:
            f.write(md_content)
        
        print(f"✅ Markdown documentation saved to: {md_file}")
        
    except Exception as e:
        print(f"❌ Error generating Markdown docs: {e}")

def generate_api_markdown(openapi_spec: Dict[str, Any]) -> str:
    """Generate comprehensive Markdown documentation."""
    info = openapi_spec.get('info', {})
    paths = openapi_spec.get('paths', {})
    components = openapi_spec.get('components', {})
    
    md_content = f"""# {info.get('title', 'API Documentation')}

**Version:** {info.get('version', '1.0.0')}

{info.get('description', 'API Documentation')}

## Table of Contents

- [Authentication](#authentication)
- [Endpoints](#endpoints)
- [Models](#models)
- [Error Handling](#error-handling)

## Authentication

{info.get('description', 'Authentication information will be added here.')}

## Endpoints

"""
    
    # Group endpoints by tags
    endpoints_by_tag = {}
    for path, methods in paths.items():
        for method, details in methods.items():
            if method.upper() in ['GET', 'POST', 'PUT', 'DELETE', 'PATCH']:
                tags = details.get('tags', ['default'])
                for tag in tags:
                    if tag not in endpoints_by_tag:
                        endpoints_by_tag[tag] = []
                    endpoints_by_tag[tag].append({
                        'path': path,
                        'method': method.upper(),
                        'details': details
                    })
    
    # Generate documentation for each tag
    for tag, endpoints in endpoints_by_tag.items():
        md_content += f"\n### {tag.title()}\n\n"
        
        for endpoint in endpoints:
            path = endpoint['path']
            method = endpoint['method']
            details = endpoint['details']
            
            md_content += f"#### {method} {path}\n\n"
            
            # Description
            if details.get('summary'):
                md_content += f"**Summary:** {details['summary']}\n\n"
            
            if details.get('description'):
                md_content += f"{details['description']}\n\n"
            
            # Parameters
            if details.get('parameters'):
                md_content += "**Parameters:**\n\n"
                for param in details['parameters']:
                    required = " (required)" if param.get('required') else ""
                    md_content += f"- `{param['name']}` ({param.get('in', 'query')}){required}: {param.get('description', 'No description')}\n"
                md_content += "\n"
            
            # Request body
            if details.get('requestBody'):
                md_content += "**Request Body:**\n\n"
                content = details['requestBody'].get('content', {})
                for content_type, schema_info in content.items():
                    md_content += f"Content-Type: `{content_type}`\n\n"
                    if schema_info.get('schema'):
                        md_content += "```json\n"
                        md_content += json.dumps(schema_info['schema'], indent=2)
                        md_content += "\n```\n\n"
            
            # Responses
            if details.get('responses'):
                md_content += "**Responses:**\n\n"
                for status_code, response_info in details['responses'].items():
                    description = response_info.get('description', 'No description')
                    md_content += f"- `{status_code}`: {description}\n"
                md_content += "\n"
            
            md_content += "---\n\n"
    
    # Add models section
    if components.get('schemas'):
        md_content += "\n## Models\n\n"
        for model_name, model_schema in components['schemas'].items():
            md_content += f"### {model_name}\n\n"
            if model_schema.get('description'):
                md_content += f"{model_schema['description']}\n\n"
            
            if model_schema.get('properties'):
                md_content += "**Properties:**\n\n"
                for prop_name, prop_schema in model_schema['properties'].items():
                    prop_type = prop_schema.get('type', 'unknown')
                    prop_desc = prop_schema.get('description', 'No description')
                    required = " (required)" if prop_name in model_schema.get('required', []) else ""
                    md_content += f"- `{prop_name}` ({prop_type}){required}: {prop_desc}\n"
                md_content += "\n"
            
            md_content += "---\n\n"
    
    # Add error handling section
    md_content += """
## Error Handling

The API uses standard HTTP status codes to indicate the success or failure of requests:

- `200 OK` - Request successful
- `201 Created` - Resource created successfully
- `400 Bad Request` - Invalid request parameters
- `401 Unauthorized` - Authentication required
- `403 Forbidden` - Access denied
- `404 Not Found` - Resource not found
- `422 Unprocessable Entity` - Validation error
- `500 Internal Server Error` - Server error

Error responses include a JSON object with error details:

```json
{
  "detail": "Error description",
  "error_type": "ErrorType",
  "status_code": 400
}
```

## Rate Limiting

Rate limiting information will be added here when implemented.

## SDKs and Code Examples

Code examples and SDK information will be added here.
"""
    
    return md_content

def generate_postman_collection(openapi_spec: Dict[str, Any], output_path: Path):
    """Generate Postman collection from OpenAPI spec."""
    try:
        # This would require a library like openapi-to-postman
        # For now, we'll create a basic structure
        collection = {
            "info": {
                "name": openapi_spec.get('info', {}).get('title', 'API Collection'),
                "description": openapi_spec.get('info', {}).get('description', ''),
                "version": openapi_spec.get('info', {}).get('version', '1.0.0')
            },
            "item": []
        }
        
        # Add endpoints to collection
        paths = openapi_spec.get('paths', {})
        for path, methods in paths.items():
            for method, details in methods.items():
                if method.upper() in ['GET', 'POST', 'PUT', 'DELETE', 'PATCH']:
                    item = {
                        "name": details.get('summary', f"{method.upper()} {path}"),
                        "request": {
                            "method": method.upper(),
                            "header": [],
                            "url": {
                                "raw": f"{{{{base_url}}}}{path}",
                                "host": ["{{base_url}}"],
                                "path": path.split('/')[1:]
                            }
                        }
                    }
                    collection["item"].append(item)
        
        # Save collection
        collection_file = output_path / "postman_collection.json"
        with open(collection_file, 'w', encoding='utf-8') as f:
            json.dump(collection, f, indent=2, ensure_ascii=False)
        
        print(f"✅ Postman collection saved to: {collection_file}")
        
    except Exception as e:
        print(f"❌ Error generating Postman collection: {e}")

def create_index_html(output_path: Path):
    """Create an index.html file that links to all documentation."""
    index_content = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>AgentFlow API Documentation</title>
    <style>
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            line-height: 1.6;
            color: #333;
            max-width: 800px;
            margin: 0 auto;
            padding: 2rem;
            background: #f5f5f5;
        }
        .container {
            background: white;
            padding: 2rem;
            border-radius: 10px;
            box-shadow: 0 2px 10px rgba(0,0,0,0.1);
        }
        h1 {
            color: #2563eb;
            border-bottom: 3px solid #2563eb;
            padding-bottom: 0.5rem;
        }
        .links {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(250px, 1fr));
            gap: 1rem;
            margin-top: 2rem;
        }
        .link-card {
            background: #f8f9fa;
            padding: 1.5rem;
            border-radius: 8px;
            text-decoration: none;
            color: #333;
            border: 2px solid transparent;
            transition: all 0.3s ease;
        }
        .link-card:hover {
            border-color: #2563eb;
            transform: translateY(-2px);
        }
        .link-card h3 {
            margin: 0 0 0.5rem 0;
            color: #2563eb;
        }
        .link-card p {
            margin: 0;
            color: #666;
            font-size: 0.9rem;
        }
    </style>
</head>
<body>
    <div class="container">
        <h1>AgentFlow API Documentation</h1>
        <p>Choose your preferred documentation format:</p>
        
        <div class="links">
            <a href="swagger.html" class="link-card">
                <h3>Swagger UI</h3>
                <p>Interactive API documentation with testing capabilities</p>
            </a>
            
            <a href="redoc.html" class="link-card">
                <h3>ReDoc</h3>
                <p>Clean, responsive documentation with excellent navigation</p>
            </a>
            
            <a href="scalar.html" class="link-card">
                <h3>Scalar</h3>
                <p>Modern, beautiful API documentation</p>
            </a>
            
            <a href="elements.html" class="link-card">
                <h3>Elements</h3>
                <p>Stoplight's comprehensive documentation platform</p>
            </a>
            
            <a href="rapidoc.html" class="link-card">
                <h3>RapiDoc</h3>
                <p>Feature-rich documentation with customizable themes</p>
            </a>
            
            <a href="api_documentation.md" class="link-card">
                <h3>Markdown Docs</h3>
                <p>Comprehensive API documentation in Markdown format</p>
            </a>
            
            <a href="openapi.json" class="link-card">
                <h3>OpenAPI Spec</h3>
                <p>Raw OpenAPI specification in JSON format</p>
            </a>
            
            <a href="postman_collection.json" class="link-card">
                <h3>Postman Collection</h3>
                <p>Import into Postman for API testing</p>
            </a>
        </div>
    </div>
</body>
</html>
"""
    
    index_file = output_path / "index.html"
    with open(index_file, 'w', encoding='utf-8') as f:
        f.write(index_content)
    
    print(f"✅ Index page saved to: {index_file}")

def main():
    """Main function to generate all documentation."""
    print("🚀 Starting AgentFlow API documentation generation...")
    
    # Setup output directory
    output_dir = setup_output_directory()
    print(f"📁 Output directory: {output_dir}")
    
    # Generate OpenAPI specification
    print("\n📋 Generating OpenAPI specification...")
    openapi_spec = generate_openapi_spec(output_path=output_dir)
    
    if not openapi_spec:
        print("❌ Failed to generate OpenAPI spec. Exiting.")
        return
    
    # Generate static HTML documentation
    print("\n🎨 Generating static HTML documentation...")
    generate_static_docs(openapi_spec, output_dir)
    
    # Generate Markdown documentation
    print("\n📝 Generating Markdown documentation...")
    generate_markdown_docs(openapi_spec, output_dir)
    
    # Generate Postman collection
    print("\n📮 Generating Postman collection...")
    generate_postman_collection(openapi_spec, output_dir)
    
    # Create index page
    print("\n🏠 Creating index page...")
    create_index_html(output_dir)
    
    print(f"\n✅ Documentation generation complete!")
    print(f"📂 All files saved to: {output_dir}")
    print(f"🌐 Open {output_dir}/index.html to view all documentation options")

if __name__ == "__main__":
    main() 