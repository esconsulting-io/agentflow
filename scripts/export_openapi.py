#!/usr/bin/env python3
"""Export a deterministic OpenAPI document for a selected route prefix."""

from argparse import ArgumentParser
from collections import deque
import copy
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI

_SCHEMA_REF_PREFIX = "#/components/schemas/"


def _schema_refs(value: Any) -> set[str]:
    """Names of every component schema ``value`` references directly."""
    if isinstance(value, dict):
        refs = (
            {value["$ref"].removeprefix(_SCHEMA_REF_PREFIX)}
            if str(value.get("$ref", "")).startswith(_SCHEMA_REF_PREFIX)
            else set()
        )
        for item in value.values():
            refs |= _schema_refs(item)
        return refs
    if isinstance(value, list):
        refs: set[str] = set()
        for item in value:
            refs |= _schema_refs(item)
        return refs
    return set()


def build_openapi_schema(app: FastAPI, path_prefix: str) -> dict[str, Any]:
    """The schema ``app`` serves, narrowed to paths under ``path_prefix`` and the component schemas they reach."""
    schema = copy.deepcopy(app.openapi())
    paths = {path: operations for path, operations in schema["paths"].items() if path.startswith(path_prefix)}
    if not paths:
        raise ValueError(f"No routes found under {path_prefix!r}")
    schema["paths"] = paths

    components = schema.get("components", {})
    schemas = components.get("schemas", {})
    reachable: set[str] = set()
    pending = deque(_schema_refs(paths))
    while pending:
        name = pending.popleft()
        if name in reachable:
            continue
        reachable.add(name)
        pending.extend(_schema_refs(schemas[name]))
    if reachable:
        components["schemas"] = {name: schemas[name] for name in sorted(reachable)}
    else:
        components.pop("schemas", None)
    if "components" in schema and not components:
        del schema["components"]
    return schema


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
