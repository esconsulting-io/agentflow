from fastapi import FastAPI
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
