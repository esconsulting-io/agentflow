"""Inspect an artifact type's spec — label, icon, actions, teaching prompt.

Companion to ``scripts/inspect_agent.py``. Prints the full spec for a given
artifact type: metadata, declared actions (both state-diff and per-event),
the teaching prompt the LLM sees, and a freshly-computed preview from
sample content.

Usage::

    uv run python scripts/inspect_artifact.py draft_email
    uv run python scripts/inspect_artifact.py draft_email --json
    uv run python scripts/inspect_artifact.py --list       # all registered types

Prints a human-readable breakdown by default. ``--json`` returns the same
data as a machine-readable structure so scripts can grep it. ``--list``
short-circuits and prints just the registered type names + labels.
"""

from __future__ import annotations

import argparse
import inspect
import json
from pathlib import Path
import sys

# Allow ``uv run python scripts/inspect_artifact.py`` without needing ``-m``.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from framework.artifacts.defaults import _DEFAULTS, load_artifact_defaults  # noqa: E402
from framework.artifacts.manifest import artifact_manifest, artifact_manifests  # noqa: E402
from framework.artifacts.specs import (  # noqa: E402
    _CONTENT_SCHEMAS,
    _EVENT_ACTIONS,
    _EVENT_FOLLOW_UP_ACTIONS,
    _EVENT_SCHEMAS,
    _STATE_SCHEMAS,
)
from framework.artifacts.summarizers import _SUMMARIZERS  # noqa: E402


def _spec_to_dict(name: str) -> dict:
    """Assemble the full in-memory spec for ``name`` — ArtifactDefault fields
    plus the sibling registries (event actions, schemas). Returns ``{}`` if
    the type is not registered so callers can distinguish via ``bool()``."""
    default = _DEFAULTS.get(name)
    if default is None:
        return {}
    content_schema = _CONTENT_SCHEMAS.get(name)
    event_actions = sorted(_EVENT_ACTIONS.get(name, frozenset()))
    event_follow_up_actions = sorted(_EVENT_FOLLOW_UP_ACTIONS.get(name, frozenset()))
    event_schemas = {action: schema.model_json_schema() for action, schema in _EVENT_SCHEMAS.get(name, {}).items()}
    state_schema = _STATE_SCHEMAS.get(name)
    return {
        "name": default.name,
        "label": default.label,
        "icon": default.icon,
        "description": default.description,
        "default_status": default.default_status,
        "in_progress_status": default.in_progress_status,
        "supports_streaming": default.supports_streaming,
        "display_mode": default.display_mode,
        "default_agents": list(default.default_agents),
        "state_actions": dict(default.actions or {}),
        "backend_actions": list(default.backend_actions),
        "event_actions": event_actions,
        "event_follow_up_actions": event_follow_up_actions,
        "event_schemas": event_schemas,
        "state_schema": state_schema.model_json_schema() if state_schema is not None else None,
        "content_schema": content_schema.model_json_schema() if content_schema is not None else None,
        "teaching_prompt": default.body,
        "summarizer_source": _summarizer_source(name),
    }


def _summarizer_source(name: str) -> str | None:
    """Return ``module:function`` for the registered summarizer, if any."""
    fn = _SUMMARIZERS.get(name)
    if fn is None:
        return None
    module = getattr(fn, "__module__", "?")
    qualname = getattr(fn, "__qualname__", getattr(fn, "__name__", "?"))
    try:
        source_file = inspect.getsourcefile(fn)
    except TypeError:
        source_file = None
    return f"{module}:{qualname}" + (f" ({source_file})" if source_file else "")


def _print_text(spec: dict) -> None:
    title = f"Artifact: {spec['name']}"
    print(title)
    print("─" * len(title))
    print(f"  label:               {spec['label']}")
    print(f"  icon:                {spec['icon']}")
    print(f"  description:         {spec['description']}")
    print(f"  default_status:      {spec['default_status']}")
    print(f"  in_progress_status:  {spec['in_progress_status'] or '(none)'}")
    print(f"  supports_streaming:  {spec['supports_streaming']}")
    print(f"  display_mode:        {spec['display_mode']}")
    print(f"  default_agents:      {', '.join(spec['default_agents']) or '(none)'}")
    print(f"  summarizer:          {spec['summarizer_source'] or '(unregistered — falls through to passthrough)'}")

    state_actions = spec["state_actions"]
    print("\n  state actions (fire on PATCH /state transitions):")
    if state_actions:
        for action, ts_key in state_actions.items():
            print(f"    {action:<24} timestamp_key = {ts_key!r}")
    else:
        print("    (none)")

    backend_actions = spec["backend_actions"]
    print("\n  backend actions (specialized artifact action routes):")
    if backend_actions:
        for action in backend_actions:
            print(f"    {action}")
    else:
        print("    (none)")

    event_actions = spec["event_actions"]
    event_schemas = spec["event_schemas"]
    print("\n  event actions (fire via POST /api/v1/artifacts/{id}/action):")
    if event_actions:
        for action in event_actions:
            schema_note = " (schema)" if action in event_schemas else ""
            print(f"    {action}{schema_note}")
    else:
        print("    (none)")

    if spec["content_schema"]:
        print("\n  content schema (Pydantic, published via /artifact-types/schemas):")
        print(_indent(json.dumps(spec["content_schema"], indent=2), 4))

    if spec["state_schema"]:
        print("\n  state schema (Pydantic, published via /artifact-types/schemas):")
        print(_indent(json.dumps(spec["state_schema"], indent=2), 4))

    for action, schema in event_schemas.items():
        print(f"\n  event schema for {action!r}:")
        print(_indent(json.dumps(schema, indent=2), 4))

    if spec["teaching_prompt"]:
        print("\n  teaching prompt (rendered verbatim by available_artifacts block):")
        print(_indent(spec["teaching_prompt"], 4))


def _indent(text: str, spaces: int) -> str:
    pad = " " * spaces
    return "\n".join(pad + line for line in text.splitlines())


def _print_list() -> None:
    rows = sorted((d.name, d.label, d.description) for d in _DEFAULTS.values())
    if not rows:
        print("(no artifacts registered — discovery did not populate _DEFAULTS)")
        return
    name_w = max(len(r[0]) for r in rows)
    label_w = max(len(r[1]) for r in rows)
    for name, label, desc in rows:
        print(f"  {name:<{name_w}}  {label:<{label_w}}  {desc}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Inspect a registered artifact type's spec + schemas.",
    )
    parser.add_argument("name", nargs="?", help="Artifact type name (e.g. draft_email).")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of a human-readable table.")
    parser.add_argument("--manifest", action="store_true", help="Emit the generated artifact manifest as JSON.")
    parser.add_argument("--list", action="store_true", help="List all registered artifact types and exit.")
    args = parser.parse_args()

    load_artifact_defaults()

    if args.list:
        if args.manifest:
            print(json.dumps(artifact_manifests(), indent=2))
            return 0
        _print_list()
        return 0

    if not args.name:
        parser.error("name is required unless --list is passed.")

    spec = _spec_to_dict(args.name)
    if not spec:
        available = ", ".join(sorted(_DEFAULTS.keys())) or "(none registered)"
        print(f"Artifact type {args.name!r} is not registered.\nAvailable: {available}", file=sys.stderr)
        return 1

    if args.manifest:
        print(json.dumps(artifact_manifest(args.name), indent=2))
        return 0

    if args.json:
        print(json.dumps(spec, indent=2))
    else:
        _print_text(spec)
    return 0


if __name__ == "__main__":
    sys.exit(main())
