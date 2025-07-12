# API Overview

The AgentFlow API is a RESTful API that provides comprehensive access to all AgentFlow functionality.

## Base URL

```
http://localhost:8000  # Development
https://api.agentflow.dev  # Production (when available)
```

## Authentication

Currently, the API is open for development. Authentication will be added in future versions.

## Content Types

The API accepts and returns JSON data:

- **Request Content-Type**: `application/json`
- **Response Content-Type**: `application/json`

## API Specification

The complete OpenAPI specification is available at:
- JSON format: `/openapi.json`
- Interactive docs: `/docs`, `/redoc`, `/docs/scalar`, etc.

## Interactive Documentation

<swagger-ui src="/openapi.json"/>

## Rate Limiting

No rate limits are currently enforced, but they may be added in production deployments.

## Error Handling

The API uses standard HTTP status codes. See [Error Handling](error-handling.md) for details.
