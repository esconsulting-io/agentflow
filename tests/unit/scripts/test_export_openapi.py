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

    @app.get("/internal/widgets")
    def list_internal_widgets() -> list[str]:
        return []

    schema = build_openapi_schema(app, "/api/v1")

    assert set(schema["paths"]) == {"/api/v1/widgets"}


def test_build_openapi_schema_rejects_unknown_prefix() -> None:
    app = FastAPI(title="Contract test", version="1.0.0")

    with pytest.raises(ValueError, match="No routes found under '/api/v2'"):
        build_openapi_schema(app, "/api/v2")


def test_build_openapi_schema_exports_the_served_schema() -> None:
    """The export is the schema the application serves, so 422s document ``ApiErrorBody``."""
    from main import app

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
