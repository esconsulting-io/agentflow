#!/usr/bin/env python3
"""
Enhanced API Documentation for AgentFlow

This module provides multiple documentation interfaces for the AgentFlow API
using different documentation tools like Scalar, Elements, RapiDoc, etc.
"""

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from openapipages import Elements, RapiDoc, ReDoc, Scalar, SwaggerUI

def add_documentation_routes(app: FastAPI):
    """Add enhanced documentation routes to the FastAPI app."""
    
    @app.get("/docs/swagger", response_class=HTMLResponse, include_in_schema=False)
    async def get_swagger_ui(request: Request):
        """Enhanced Swagger UI with custom configuration."""
        return SwaggerUI(
            title="AgentFlow API - Swagger UI",
            openapi_url=str(request.url_for("openapi")),
            swagger_ui_parameters={
                "deepLinking": True,
                "displayRequestDuration": True,
                "docExpansion": "list",
                "filter": True,
                "showExtensions": True,
                "showCommonExtensions": True,
                "tryItOutEnabled": True,
                "supportedSubmitMethods": ["get", "post", "put", "delete", "patch"],
                "defaultModelExpandDepth": 2,
                "defaultModelsExpandDepth": 2,
                "persistAuthorization": True,
                "layout": "BaseLayout",
                "operationsSorter": "alpha",
                "tagsSorter": "alpha"
            }
        ).render()
    
    @app.get("/docs/redoc", response_class=HTMLResponse, include_in_schema=False)
    async def get_redoc(request: Request):
        """Enhanced ReDoc documentation."""
        return ReDoc(
            title="AgentFlow API - ReDoc",
            openapi_url=str(request.url_for("openapi")),
            redoc_options={
                "theme": {
                    "colors": {
                        "primary": {
                            "main": "#2563eb"
                        }
                    }
                },
                "hideDownloadButton": False,
                "hideHostname": False,
                "hideLoading": False,
                "nativeScrollbars": False,
                "requiredPropsFirst": True,
                "sortPropsAlphabetically": True,
                "expandResponses": "200,201",
                "jsonSampleExpandLevel": 2,
                "hideSchemaTitles": False,
                "simpleOneOfTypeLabel": False,
                "menuToggle": True,
                "scrollYOffset": 0,
                "hideSchemaPattern": False,
                "expandDefaultServerVariables": True,
                "maxDisplayedEnumValues": 10
            }
        ).render()
    
    @app.get("/docs/scalar", response_class=HTMLResponse, include_in_schema=False)
    async def get_scalar(request: Request):
        """Modern Scalar API documentation."""
        return Scalar(
            title="AgentFlow API - Scalar",
            openapi_url=str(request.url_for("openapi")),
            scalar_options={
                "theme": "default",
                "layout": "modern",
                "showSidebar": True,
                "hideModels": False,
                "hideDownloadButton": False,
                "darkMode": False,
                "forceDarkModeState": "light",
                "hideTestRequestButton": False,
                "metaData": {
                    "title": "AgentFlow API Documentation",
                    "description": "Comprehensive AI Agent Framework API",
                    "ogDescription": "Production-ready AI agent framework with knowledge bases, tools, and streaming support"
                }
            }
        ).render()
    
    @app.get("/docs/elements", response_class=HTMLResponse, include_in_schema=False)
    async def get_elements(request: Request):
        """Stoplight Elements documentation."""
        return Elements(
            title="AgentFlow API - Elements",
            openapi_url=str(request.url_for("openapi")),
            elements_options={
                "hideInternal": False,
                "hideSchemas": False,
                "hideExport": False,
                "hideTryIt": False,
                "hideServerInfo": False,
                "router": "hash",
                "layout": "sidebar",
                "logo": "https://raw.githubusercontent.com/SynclyUS/agentflow/main/docs/assets/logo.png"
            }
        ).render()
    
    @app.get("/docs/rapidoc", response_class=HTMLResponse, include_in_schema=False)
    async def get_rapidoc(request: Request):
        """RapiDoc documentation interface."""
        return RapiDoc(
            title="AgentFlow API - RapiDoc",
            openapi_url=str(request.url_for("openapi")),
            rapidoc_options={
                "theme": "light",
                "bg-color": "#ffffff",
                "text-color": "#333333",
                "header-color": "#2563eb",
                "primary-color": "#2563eb",
                "render-style": "read",
                "schema-style": "tree",
                "schema-expand-level": 2,
                "schema-description-expanded": True,
                "default-schema-tab": "schema",
                "response-area-height": "400px",
                "show-info": True,
                "show-components": True,
                "show-header": True,
                "allow-try": True,
                "allow-authentication": True,
                "allow-spec-url-load": False,
                "allow-spec-file-load": False,
                "sort-tags": True,
                "sort-endpoints-by": "method",
                "nav-bg-color": "#f8f9fa",
                "nav-text-color": "#333333",
                "nav-hover-bg-color": "#e9ecef",
                "nav-hover-text-color": "#000000",
                "nav-accent-color": "#2563eb",
                "nav-item-spacing": "relaxed",
                "use-path-in-nav-bar": False,
                "info-description-headings-in-navbar": True,
                "update-route": True,
                "route-prefix": "#",
                "goto-path": "",
                "fill-request-fields-with-example": True,
                "persist-auth": True
            }
        ).render()
    
    @app.get("/docs/overview", response_class=HTMLResponse, include_in_schema=False)
    async def get_docs_overview():
        """Documentation overview page with links to all documentation interfaces."""
        return HTMLResponse(content="""
        <!DOCTYPE html>
        <html lang="en">
        <head>
            <meta charset="UTF-8">
            <meta name="viewport" content="width=device-width, initial-scale=1.0">
            <title>AgentFlow API Documentation</title>
            <style>
                * {
                    margin: 0;
                    padding: 0;
                    box-sizing: border-box;
                }
                
                body {
                    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;
                    line-height: 1.6;
                    color: #333;
                    background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
                    min-height: 100vh;
                    padding: 2rem;
                }
                
                .container {
                    max-width: 1200px;
                    margin: 0 auto;
                    background: white;
                    border-radius: 20px;
                    box-shadow: 0 20px 40px rgba(0,0,0,0.1);
                    overflow: hidden;
                }
                
                .header {
                    background: linear-gradient(135deg, #2563eb 0%, #3b82f6 100%);
                    color: white;
                    padding: 3rem 2rem;
                    text-align: center;
                }
                
                .header h1 {
                    font-size: 3rem;
                    margin-bottom: 1rem;
                    font-weight: 700;
                }
                
                .header p {
                    font-size: 1.2rem;
                    opacity: 0.9;
                    max-width: 600px;
                    margin: 0 auto;
                }
                
                .content {
                    padding: 3rem 2rem;
                }
                
                .docs-grid {
                    display: grid;
                    grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
                    gap: 2rem;
                    margin-top: 2rem;
                }
                
                .doc-card {
                    background: #f8f9fa;
                    border-radius: 15px;
                    padding: 2rem;
                    transition: all 0.3s ease;
                    border: 2px solid transparent;
                    text-decoration: none;
                    color: inherit;
                    display: block;
                }
                
                .doc-card:hover {
                    transform: translateY(-5px);
                    box-shadow: 0 10px 30px rgba(0,0,0,0.1);
                    border-color: #2563eb;
                }
                
                .doc-card h3 {
                    color: #2563eb;
                    margin-bottom: 1rem;
                    font-size: 1.5rem;
                }
                
                .doc-card p {
                    color: #666;
                    margin-bottom: 1.5rem;
                }
                
                .doc-card .features {
                    list-style: none;
                    margin-bottom: 1.5rem;
                }
                
                .doc-card .features li {
                    padding: 0.3rem 0;
                    color: #555;
                }
                
                .doc-card .features li::before {
                    content: "✓";
                    color: #22c55e;
                    font-weight: bold;
                    margin-right: 0.5rem;
                }
                
                .btn {
                    display: inline-block;
                    background: #2563eb;
                    color: white;
                    padding: 0.75rem 1.5rem;
                    border-radius: 8px;
                    text-decoration: none;
                    font-weight: 500;
                    transition: background 0.3s ease;
                }
                
                .btn:hover {
                    background: #1d4ed8;
                }
                
                .intro {
                    text-align: center;
                    margin-bottom: 3rem;
                }
                
                .intro h2 {
                    font-size: 2rem;
                    margin-bottom: 1rem;
                    color: #2563eb;
                }
                
                .intro p {
                    font-size: 1.1rem;
                    color: #666;
                    max-width: 800px;
                    margin: 0 auto;
                }
                
                .quick-links {
                    background: #f0f7ff;
                    border-radius: 15px;
                    padding: 2rem;
                    margin-top: 3rem;
                }
                
                .quick-links h3 {
                    color: #2563eb;
                    margin-bottom: 1rem;
                }
                
                .quick-links ul {
                    list-style: none;
                    display: grid;
                    grid-template-columns: repeat(auto-fit, minmax(250px, 1fr));
                    gap: 1rem;
                }
                
                .quick-links a {
                    color: #2563eb;
                    text-decoration: none;
                    padding: 0.5rem;
                    border-radius: 8px;
                    transition: background 0.3s ease;
                }
                
                .quick-links a:hover {
                    background: #dbeafe;
                }
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1>AgentFlow API</h1>
                    <p>Comprehensive AI Agent Framework - Choose your preferred documentation interface</p>
                </div>
                
                <div class="content">
                    <div class="intro">
                        <h2>API Documentation Interfaces</h2>
                        <p>
                            AgentFlow provides multiple documentation interfaces to suit different preferences and use cases. 
                            Each interface offers unique features and styling options for exploring our comprehensive AI agent API.
                        </p>
                    </div>
                    
                    <div class="docs-grid">
                        <a href="/docs" class="doc-card">
                            <h3>Swagger UI (Default)</h3>
                            <p>The classic OpenAPI documentation interface with interactive testing capabilities.</p>
                            <ul class="features">
                                <li>Interactive API testing</li>
                                <li>Request/response examples</li>
                                <li>Schema validation</li>
                                <li>Authentication support</li>
                            </ul>
                            <span class="btn">Open Swagger UI</span>
                        </a>
                        
                        <a href="/docs/scalar" class="doc-card">
                            <h3>Scalar</h3>
                            <p>Modern, beautiful API documentation with excellent user experience.</p>
                            <ul class="features">
                                <li>Modern design</li>
                                <li>Fast performance</li>
                                <li>Mobile responsive</li>
                                <li>Code generation</li>
                            </ul>
                            <span class="btn">Open Scalar</span>
                        </a>
                        
                        <a href="/docs/elements" class="doc-card">
                            <h3>Elements</h3>
                            <p>Stoplight's comprehensive documentation platform with advanced features.</p>
                            <ul class="features">
                                <li>Rich content support</li>
                                <li>Advanced theming</li>
                                <li>Mock server integration</li>
                                <li>Try-it functionality</li>
                            </ul>
                            <span class="btn">Open Elements</span>
                        </a>
                        
                        <a href="/docs/redoc" class="doc-card">
                            <h3>ReDoc</h3>
                            <p>Clean, responsive documentation with excellent navigation and search.</p>
                            <ul class="features">
                                <li>Clean interface</li>
                                <li>Advanced search</li>
                                <li>Responsive design</li>
                                <li>Print-friendly</li>
                            </ul>
                            <span class="btn">Open ReDoc</span>
                        </a>
                        
                        <a href="/docs/rapidoc" class="doc-card">
                            <h3>RapiDoc</h3>
                            <p>Feature-rich documentation with customizable themes and layouts.</p>
                            <ul class="features">
                                <li>Highly customizable</li>
                                <li>Multiple themes</li>
                                <li>Advanced filtering</li>
                                <li>Code samples</li>
                            </ul>
                            <span class="btn">Open RapiDoc</span>
                        </a>
                        
                        <a href="/docs/swagger" class="doc-card">
                            <h3>Enhanced Swagger</h3>
                            <p>Customized Swagger UI with additional features and better UX.</p>
                            <ul class="features">
                                <li>Enhanced UI</li>
                                <li>Better organization</li>
                                <li>Custom styling</li>
                                <li>Improved navigation</li>
                            </ul>
                            <span class="btn">Open Enhanced Swagger</span>
                        </a>
                    </div>
                    
                    <div class="quick-links">
                        <h3>Quick Links</h3>
                        <ul>
                            <li><a href="/openapi.json">📄 OpenAPI Specification (JSON)</a></li>
                            <li><a href="/health">🏥 Health Check</a></li>
                            <li><a href="/system/info">ℹ️ System Information</a></li>
                            <li><a href="/agents">🤖 List Agents</a></li>
                            <li><a href="/tools">🔧 List Tools</a></li>
                            <li><a href="/knowledge-bases">📚 Knowledge Bases</a></li>
                        </ul>
                    </div>
                </div>
            </div>
        </body>
        </html>
        """)

if __name__ == "__main__":
    # Example usage
    from fastapi import FastAPI
    
    app = FastAPI()
    add_documentation_routes(app)
    
    print("Documentation routes added successfully!")
    print("Available documentation interfaces:")
    print("- /docs/overview - Documentation overview")
    print("- /docs - Default Swagger UI")
    print("- /docs/swagger - Enhanced Swagger UI")
    print("- /docs/redoc - ReDoc")
    print("- /docs/scalar - Scalar")
    print("- /docs/elements - Elements")
    print("- /docs/rapidoc - RapiDoc") 