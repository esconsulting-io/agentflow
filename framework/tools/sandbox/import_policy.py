"""Static and runtime policy for sandbox module imports."""

from __future__ import annotations

import re

_ALLOWED_IMPORT_PREFIXES = ("./", "../")
_ALLOWED_IMPORT_ROOTS = ("@agentflow/sandbox",)
_DISALLOWED_IMPORT_PREFIXES = (
    "http://",
    "https://",
    "npm:",
    "jsr:",
    "node:",
)
_FROM_OR_SIDE_EFFECT_IMPORT_RE = re.compile(
    r"""(?:^\s*import\s+|\bfrom\s+)['"]([^'"]+)['"]""",
    re.MULTILINE,
)
_DYNAMIC_IMPORT_RE = re.compile(r"""import\s*\(\s*['"]([^'"]+)['"]\s*\)""")


def sandbox_import_restriction_flags() -> list[str]:
    """Deno flags that block remote/npm/jsr resolution for customer modules."""
    return ["--deny-import", "--no-remote", "--no-npm"]


def validate_sandbox_module_imports(source: str, *, field_name: str = "source") -> None:
    """Reject customer module imports outside the bundled SDK and relative files."""
    for specifier in _iter_import_specifiers(source):
        _validate_import_specifier(specifier, field_name=field_name)


def _iter_import_specifiers(source: str) -> list[str]:
    specifiers: list[str] = []
    for pattern in (_FROM_OR_SIDE_EFFECT_IMPORT_RE, _DYNAMIC_IMPORT_RE):
        specifiers.extend(match.group(1) for match in pattern.finditer(source))
    return specifiers


def _validate_import_specifier(specifier: str, *, field_name: str) -> None:
    normalized = specifier.strip()
    if any(normalized.startswith(prefix) for prefix in _DISALLOWED_IMPORT_PREFIXES):
        raise ValueError(f"'{field_name}' contains disallowed external import {specifier!r}")
    if normalized.startswith(_ALLOWED_IMPORT_PREFIXES):
        return
    if normalized == _ALLOWED_IMPORT_ROOTS[0] or normalized.startswith(f"{_ALLOWED_IMPORT_ROOTS[0]}/"):
        return
    raise ValueError(f"'{field_name}' contains disallowed external import {specifier!r}")


__all__ = [
    "sandbox_import_restriction_flags",
    "validate_sandbox_module_imports",
]
