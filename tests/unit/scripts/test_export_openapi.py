import json

from fastapi import FastAPI
from pydantic import BaseModel
import pytest

from scripts.export_openapi import build_openapi_schema


def test_build_openapi_schema_includes_only_selected_prefix() -> None:
    app = FastAPI(title="Contract test", version="1.0.0")

    @app.get("/api/v1/widgets")
    def list_widgets() -> list[str]:
        return []

    @app.get("/api/v10/widgets")
    def list_future_widgets() -> list[str]:
        return []

    @app.get("/internal/widgets")
    def list_internal_widgets() -> list[str]:
        return []

    schema = build_openapi_schema(app, "/api/v1")

    assert set(schema["paths"]) == {"/api/v1/widgets"}
    combined = build_openapi_schema(app, ["/api/v1", "/internal"])
    assert set(combined["paths"]) == {"/api/v1/widgets", "/internal/widgets"}


def test_build_openapi_schema_rejects_unknown_prefix() -> None:
    app = FastAPI(title="Contract test", version="1.0.0")

    with pytest.raises(ValueError, match="No routes found under '/api/v2'"):
        build_openapi_schema(app, "/api/v2")


def test_build_openapi_schema_exports_the_served_schema() -> None:
    """The export is the schema the application serves, so 422s document ``ApiErrorBody``."""
    from agentflow_core.main import app

    served = app.openapi()
    schema = build_openapi_schema(app, "/api/v1")

    assert schema["paths"] == {path: ops for path, ops in served["paths"].items() if path.startswith("/api/v1")}
    serialized = json.dumps(schema)
    assert "HTTPValidationError" not in serialized
    assert '"ValidationError"' not in serialized
    chat_responses = schema["paths"]["/api/v1/agents/{agent_id}/chat"]["post"]["responses"]
    assert chat_responses["422"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ApiErrorBody"
    }
    assert set(schema["components"]["schemas"]) <= set(served["components"]["schemas"])
    assert "ApiErrorBody" in schema["components"]["schemas"]
    # FastAPI qualifies duplicate model names with module paths, leaking package moves into SDK types.
    # Generated Body_ names also contain "__" around route parameters.
    assert not [name for name in schema["components"]["schemas"] if "__" in name and not name.startswith("Body_")]

    # Generated consumers must retain nested JSON values, rather than an opaque
    # unknown that cannot satisfy their existing frontmatter contracts.
    from jsonschema import Draft202012Validator
    from pydantic import JsonValue, TypeAdapter

    value = {"nested": [None, True, 3.14, "text", {"enabled": False}]}
    validator = Draft202012Validator({"$ref": "#/components/schemas/JsonValue", "components": schema["components"]})
    validator.validate(value)
    assert TypeAdapter(JsonValue).validate_python(value) == value
    assert schema["components"]["schemas"]["JsonValue"]["anyOf"][-1] == {
        "type": "object",
        "additionalProperties": {"$ref": "#/components/schemas/JsonValue"},
    }


def test_build_openapi_schema_keeps_only_component_schemas_the_selected_paths_reach() -> None:
    app = FastAPI(title="Contract test", version="1.0.0")

    class Part(BaseModel):
        name: str

    class Widget(BaseModel):
        part: Part

    class Secret(BaseModel):
        value: str

    @app.post("/api/v1/widgets")
    def create_widget(widget: Widget) -> Widget:
        return widget

    @app.post("/internal/secrets")
    def create_secret(secret: Secret) -> Secret:
        return secret

    schema = build_openapi_schema(app, "/api/v1")

    assert set(schema["components"]["schemas"]) == {"Part", "Widget", "HTTPValidationError", "ValidationError"}


def test_chat_and_run_replay_publish_the_same_decoded_sse_schema() -> None:
    from agentflow_core.app.asgi import app
    from agentflow_core.models.executable import EventType

    schema = build_openapi_schema(app, "/api/v1")
    chat = schema["paths"]["/api/v1/agents/{agent_id}/chat"]["post"]["responses"]
    replay = schema["paths"]["/api/v1/conversations/{conversation_id}/runs/{run_id}/events"]["get"]["responses"]
    canonical = schema["paths"]["/api/v1/runs/{run_id}/events"]["get"]["responses"]
    for responses in (chat, replay, canonical):
        assert responses["200"]["content"]["text/event-stream"]["x-sse-data-schema"] == {
            "$ref": "#/components/schemas/RunStreamEvent"
        }
    assert chat["200"]["content"]["application/json"]["schema"]["$ref"].endswith("/AgentChatReceipt")
    assert chat["202"]["content"]["application/json"]["schema"]["$ref"].endswith("/CallbackChatAccepted")
    for method, path in [
        ("get", "/api/v1/conversations/{conversation_id}/changes/stream"),
        ("get", "/api/v1/conversations/{conversation_id}/stream"),
        ("get", "/api/v1/batches/{batch_id}/stream"),
        ("post", "/api/v1/agents/{agent_id}/conversations/{conversation_id}/compress"),
    ]:
        media = schema["paths"][path][method]["responses"]["200"]["content"]
        assert set(media) == {"text/event-stream"}, path
    mapping = schema["components"]["schemas"]["RunStreamEvent"]["discriminator"]["mapping"]
    assert {event.value for event in EventType} == {
        name for name, ref in mapping.items() if ref.endswith("/ExecutionFrame")
    }
