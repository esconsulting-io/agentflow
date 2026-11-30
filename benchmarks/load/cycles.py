"""Create/read/update/delete cycles for the write-path profile.

Writes cannot be derived from the OpenAPI document the way reads are: each one
needs a valid body and some are destructive. ``cycles.json`` therefore lists
them explicitly, one self-cleaning cycle per object type, and the profile
reports how many of the API's write operations those cycles reach.

A step passes only when the response is 2xx and every ``expect`` entry holds:
each maps a dotted path in the response body to the value it must have, so a
read has to return the object the cycle created and an update has to return the
change it made.

``write_path.js`` implements the same templating for the k6 phase.
"""

import json
import os
from pathlib import Path
import re
from typing import Any

LOAD_DIR = Path(__file__).resolve().parent
# A fork or extension keeps its own additions in this directory instead of editing the files here:
# routes.json and cycles.json are merged with the ones beside this module, and
# checkout_budget.<profile>.json replaces the one here.
OVERLAY_ENV_VAR = "AGENTFLOW_LOAD_OVERLAY"
PLACEHOLDER = re.compile(r"{(\w+)}")
WRITE_METHODS = ("post", "put", "patch", "delete")
SEED_UNIQUE = "seed"


def overlay_file(name: str) -> Path | None:
    directory = os.getenv(OVERLAY_ENV_VAR)
    path = Path(directory) / name if directory else None
    return path if path is not None and path.exists() else None


def load_cycles() -> list[dict[str, Any]]:
    cycles = json.loads((LOAD_DIR / "cycles.json").read_text())
    overlay = overlay_file("cycles.json")
    return [*cycles, *json.loads(overlay.read_text())] if overlay else cycles


def render(template: Any, variables: dict[str, Any]) -> Any:
    """Fill ``{name}`` placeholders; a string that is only a placeholder keeps the value's type."""
    if isinstance(template, dict):
        return {key: render(value, variables) for key, value in template.items()}
    if isinstance(template, list):
        return [render(value, variables) for value in template]
    if not isinstance(template, str):
        return template
    whole = PLACEHOLDER.fullmatch(template)
    if whole is not None:
        return variables[whole.group(1)]
    return PLACEHOLDER.sub(lambda match: str(variables[match.group(1)]), template)


def extract(payload: Any, dotted_path: str) -> Any:
    for key in dotted_path.split("."):
        payload = payload[key]
    return payload


MISSING = object()


def mismatches(step: dict[str, Any], payload: Any, variables: dict[str, Any]) -> list[str]:
    """Return one line per ``expect`` entry the response body does not satisfy."""
    problems = []
    for dotted_path, template in step.get("expect", {}).items():
        expected = render(template, variables)
        try:
            actual = extract(payload, dotted_path)
        except (KeyError, IndexError, TypeError):
            actual = MISSING
        if actual != expected:
            found = "nothing" if actual is MISSING else repr(actual)
            problems.append(f"{dotted_path}: expected {expected!r}, found {found}")
    return problems


def step_id(cycle: dict[str, Any], step: dict[str, Any]) -> str:
    return f"{cycle['name']}.{step['name']}"


def step_route(step: dict[str, Any]) -> str:
    return f"{step['method']} {step['path']}"


def write_coverage(openapi: dict[str, Any], cycles: list[dict[str, Any]]) -> tuple[int, int]:
    """Return (write operations the API exposes, how many of them the cycles call)."""
    exposed = {
        (method.upper(), PLACEHOLDER.sub("{}", path))
        for path, operations in openapi["paths"].items()
        for method in WRITE_METHODS
        if method in operations
    }
    called = {
        (step["method"], PLACEHOLDER.sub("{}", step["path"]))
        for cycle in cycles
        for step in cycle["steps"]
        if step["method"] != "GET"
    }
    return len(exposed), len(called & exposed)
