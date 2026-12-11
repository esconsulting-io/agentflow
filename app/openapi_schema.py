"""Precise JSON wire descriptions for generated HTTP consumers."""

from app.endpoints.knowledge_bases.response_models import KnowledgeBasePreviewEvent
from app.schemas.conversation_stream import ConversationStreamEvent
from framework.utils.json_types import JsonObject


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
