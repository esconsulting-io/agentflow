"""Precise JSON wire descriptions for generated HTTP consumers."""

import asyncio

from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from agentflow_core.app.endpoints.knowledge_bases.response_models import KnowledgeBasePreviewEvent
from agentflow_core.app.schemas.conversation_stream import ConversationStreamEvent
from agentflow_core.utils.json_types import JsonObject


def build_openapi_off_event_loop(app: FastAPI) -> None:
    """Build the OpenAPI document in a worker thread when ``app.openapi_url`` is first requested.

    The build takes about 5s of CPU for this application. FastAPI runs it inside its ``async`` route, where it
    stops every other request and stream until it finishes. FastAPI's route still serves the cached document.
    """
    if app.openapi_url is None:
        return
    routes = app.router.routes
    index, served = next(
        (index, route)
        for index, route in enumerate(routes)
        if isinstance(route, Route) and route.path == app.openapi_url
    )
    building = asyncio.Lock()

    async def openapi_document(request: Request) -> Response:
        async with building:  # concurrent first requests share one build
            if app.openapi_schema is None:
                await asyncio.to_thread(app.openapi)
        return await served.endpoint(request)

    routes[index] = Route(app.openapi_url, openapi_document, name=served.name, include_in_schema=False)


def document_json_values(schema: JsonObject) -> JsonObject:
    """Express Pydantic's unconstrained JSON value as an equivalent recursive union.

    An empty JSON Schema already admits every JSON value. Enumerating those types
    lets client generators retain that contract instead of emitting ``unknown``.
    """
    schemas = schema["components"]["schemas"]
    if schemas.get("JsonValue") == {}:
        reference = {"$ref": "#/components/schemas/JsonValue"}
        schemas["JsonValue"] = {
            "anyOf": [
                {"type": "null"},
                {"type": "boolean"},
                {"type": "number"},
                {"type": "string"},
                {"type": "array", "items": reference},
                {"type": "object", "additionalProperties": reference},
            ]
        }
    return schema


def document_sse_models(schema: JsonObject) -> JsonObject:
    """Register decoded data schemas for routes that can stream.

    The media schema remains a string; x-sse-data-schema describes each decoded
    data object. The normal exporter follows those component references.
    """

    schemas = schema.setdefault("components", {}).setdefault("schemas", {})
    for model in (ConversationStreamEvent, KnowledgeBasePreviewEvent):
        event = model.model_json_schema(mode="serialization", ref_template="#/components/schemas/{model}")
        for name, definition in event.pop("$defs", {}).items():
            schemas.setdefault(name, definition)
        schemas[model.__name__] = event
    return schema
