"""Load code-managed guardrail policy documents."""

from __future__ import annotations

from pathlib import Path

_POLICIES_DIR = Path(__file__).resolve().parent / "policies"


def load_guardrail_policy_file(name: str) -> str:
    """Return the UTF-8 policy markdown for ``name`` without the ``.md`` suffix."""
    path = _POLICIES_DIR / f"{name}.md"
    return path.read_text(encoding="utf-8")
