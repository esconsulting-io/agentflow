#!/usr/bin/env python3
"""Export a deterministic OpenAPI document for a selected route prefix."""

from argparse import ArgumentParser
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi


def build_openapi_schema(app: FastAPI, path_prefix: str) -> dict[str, Any]:
    """Build an OpenAPI schema containing only routes under ``path_prefix``."""
    routes = [route for route in app.routes if getattr(route, "path", "").startswith(path_prefix)]
    if not routes:
        raise ValueError(f"No routes found under {path_prefix!r}")

    return get_openapi(
        title=app.title,
        version=app.version,
        openapi_version=app.openapi_version,
        summary=app.summary,
        description=app.description,
        routes=routes,
        tags=app.openapi_tags,
        servers=app.servers,
        terms_of_service=app.terms_of_service,
        contact=app.contact,
        license_info=app.license_info,
        separate_input_output_schemas=app.separate_input_output_schemas,
        external_docs=app.openapi_external_docs,
    )


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Destination JSON file")
    parser.add_argument("--path-prefix", default="/api/v1", help="Route prefix to include")
    args = parser.parse_args()

    from app.asgi import app

    schema = build_openapi_schema(app, args.path_prefix)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(f"{json.dumps(schema, indent=2, sort_keys=True)}\n", encoding="utf-8")


if __name__ == "__main__":
    main()
