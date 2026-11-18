"""Generate explicit ``reasoning=ReasoningCapabilities(...)`` on every ModelSpec literal.

By GENERATION, never transcription: this imports the registry as-is, reads each
spec's ``ReasoningCapabilities``, and rewrites its literal to declare exactly
those values. Hand-transcribing ~100 literals is how a 10x rate bug reached this
codebase once already.

It is RE-RUNNABLE and a no-op on any literal that already declares
``reasoning=``. That is the point: ``model_registry.py`` is a hot file, and when
a rebase or merge churns it, regenerating is safer than hand-merging capability
values.

    uv run python scripts/codemod_reasoning_capabilities.py --snapshot before.json
    uv run python scripts/codemod_reasoning_capabilities.py --apply
    uv run python scripts/codemod_reasoning_capabilities.py --snapshot after.json
    diff before.json after.json   # must be empty

The snapshot is the equivalence oracle: a whole-registry projection of every
spec's public capability payload. An empty diff across the rewrite proves the
generated literals mean exactly what the previous declarations meant.
"""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import sys

REGISTRY = Path(__file__).resolve().parents[1] / "framework" / "llm" / "model_registry.py"
# Fields equal to the dataclass default are omitted from the generated literal:
# declaring them would be noise, and the default is itself the contract
# "this model publishes no reasoning controls".
_DEFAULTS: dict[str, object] = {
    "state": "unsupported",
    "effort_support": "unknown",
    "supported_efforts": (),
    "supports_max_tokens": None,
    "default_effort": None,
    "supports_enabled": False,
    "supports_disabled": False,
}
_FIELD_ORDER = list(_DEFAULTS)


def _derived_capabilities() -> dict[str, dict[str, object]]:
    """Every code-owned spec's capabilities, exactly as the running registry holds them."""
    from framework.llm import model_registry

    return {
        model_id: {field: getattr(spec.reasoning, field) for field in _FIELD_ORDER}
        for model_id, spec in model_registry._code_model_specs().items()
    }


def snapshot(path: Path) -> None:
    from framework.llm import model_registry
    from framework.llm.reasoning import reasoning_capability_payload

    payloads = {
        model_id: reasoning_capability_payload(spec.reasoning)
        for model_id, spec in model_registry._code_model_specs().items()
    }
    path.write_text(json.dumps(payloads, indent=2, sort_keys=True) + "\n")
    print(f"wrote {len(payloads)} capability payloads to {path}")


def _render(values: dict[str, object], indent: str) -> str:
    declared = [(name, values[name]) for name in _FIELD_ORDER if values[name] != _DEFAULTS[name]]
    if not declared:
        return ""
    inner = indent + "    "
    lines = [f"{indent}reasoning=ReasoningCapabilities("]
    lines += [f"{inner}{name}={value!r}," for name, value in declared]
    lines.append(f"{indent}),")
    return "\n".join(lines) + "\n"


def apply() -> int:
    derived = _derived_capabilities()
    source = REGISTRY.read_text()
    lines = source.splitlines(keepends=True)

    # Each ModelSpec call is a dict value; the key names the model it declares.
    calls: list[tuple[str, ast.Call]] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values, strict=True):
            if (
                isinstance(key, ast.Constant)
                and isinstance(key.value, str)
                and isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and value.func.id == "ModelSpec"
            ):
                calls.append((key.value, value))

    edits: list[tuple[int, int, str]] = []
    for model_id, call in calls:
        if any(keyword.arg == "reasoning" for keyword in call.keywords):
            continue  # already generated — re-runs are no-ops
        values = derived.get(model_id)
        if values is None:
            raise SystemExit(f"{model_id} is declared in the literal but absent from the running registry")
        rendered = _render(values, indent="        ")
        if len(call.args) >= 5:
            # The 5th positional argument is the retired effort-list declaration.
            legacy = call.args[4]
            if legacy.lineno != legacy.end_lineno:
                raise SystemExit(f"{model_id}: multi-line legacy declaration needs a manual rewrite")
            edits.append((legacy.lineno - 1, legacy.lineno, rendered))
        elif rendered:
            anchor = call.keywords[0].value.lineno - 1
            edits.append((anchor, anchor, rendered))

    for start, end, replacement in sorted(edits, reverse=True):
        lines[start:end] = [replacement] if replacement else []
    REGISTRY.write_text("".join(lines))
    print(f"rewrote {len(edits)} ModelSpec literals — now run: uv run ruff format {REGISTRY}")
    return len(edits)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, help="write the capability-payload equivalence oracle here")
    parser.add_argument("--apply", action="store_true", help="rewrite the ModelSpec literals in place")
    args = parser.parse_args()
    if args.snapshot:
        snapshot(args.snapshot)
    if args.apply:
        apply()
    if not args.snapshot and not args.apply:
        parser.print_help()
        sys.exit(2)


if __name__ == "__main__":
    main()
