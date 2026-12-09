"""The one boolean dialect for environment configuration (rulebook CFG-2).

Every boolean read from the environment, whether a ``Settings`` field or a module-level constant, accepts exactly
``true/false``, ``1/0``, ``yes/no`` or ``on/off`` (any case, surrounding whitespace ignored). Unset or blank means
the declared default. Anything else fails startup: a typo must not silently turn a switch off.

This module is a leaf: it imports only the standard library and pydantic.
"""

from __future__ import annotations

import os
from typing import Annotated

from pydantic import BeforeValidator, ValidationInfo
from pydantic_core import PydanticUseDefault

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


def parse_bool(name: str, raw: str) -> bool | None:
    """Parse ``raw`` as a boolean in the one accepted dialect; ``None`` when it is blank (use the default)."""
    normalized = raw.strip().lower()
    if not normalized:
        return None
    if normalized in _TRUE:
        return True
    if normalized in _FALSE:
        return False
    raise ValueError(f"{name} must be a boolean value: true/false, 1/0, yes/no, or on/off.")


def env_bool(name: str, *, default: bool) -> bool:
    """Read a boolean environment variable at call time; unset or blank is ``default``."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    parsed = parse_bool(name, raw)
    return default if parsed is None else parsed


def _strict_env_bool(value: object, info: ValidationInfo) -> object:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        parsed = parse_bool(info.field_name or "value", value)
        if parsed is None:
            raise PydanticUseDefault()
        return parsed
    raise ValueError("must be a boolean value: true/false, 1/0, yes/no, or on/off.")


StrictEnvBool = Annotated[bool, BeforeValidator(_strict_env_bool)]
"""A ``Settings`` boolean in the one accepted dialect; blank means the field default."""
