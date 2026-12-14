"""Namespaced error codes registered by AgentFlow extensions at import time."""

from __future__ import annotations

import re

_EXTENSION_ID = re.compile(r"^[a-z][a-z0-9-]{0,63}$")  # the descriptor's kebab-case ``AgentFlowExtension.id``
_CODE_NAME = re.compile(r"^[a-z][a-z0-9_]{0,95}$")


class ExtensionErrorCode(str):
    """A code an extension registered with ``define_error_code``; its value is ``"<extension_id>.<name>"``."""

    __slots__ = ("description", "owner")
    owner: str
    description: str

    def __new__(cls, value: str, owner: str, description: str) -> ExtensionErrorCode:
        code = super().__new__(cls, value)
        code.owner = owner
        code.description = description
        return code


# allow[ASYNC-3/module-global-state:import-time-registry]: filled by extension registration at startup
_extension_codes: dict[str, ExtensionErrorCode] = {}


def define_error_code(extension_id: str, name: str, *, description: str) -> ExtensionErrorCode:
    """Register an extension's error code once, at import time, and return it for ``ApiError``.

    The code on the wire is ``"<extension_id>.<name>"``, so extension codes never collide with core codes or with
    another extension's. Defining the same code twice raises, because every code has exactly one owner.
    """
    if not _EXTENSION_ID.fullmatch(extension_id):
        raise ValueError(f"extension id {extension_id!r} must be the extension's lowercase kebab-case id")
    if not _CODE_NAME.fullmatch(name):
        raise ValueError(f"error code name {name!r} must be snake_case, starting with a letter")
    if not description.strip():
        raise ValueError(f"error code {extension_id}.{name} needs a description")
    value = f"{extension_id}.{name}"
    if value in _extension_codes:
        raise ValueError(f"error code {value!r} is already defined")
    code = ExtensionErrorCode(value, extension_id, description.strip())
    _extension_codes[value] = code
    return code


def snapshot_extension_error_codes_for_testing() -> dict[str, ExtensionErrorCode]:
    """A copy of the extension codes defined so far, for ``restore_extension_error_codes_for_testing``."""
    return dict(_extension_codes)


def restore_extension_error_codes_for_testing(codes: dict[str, ExtensionErrorCode]) -> None:
    """Replace the defined extension codes with ``codes``, as a snapshot captured them."""
    _extension_codes.clear()
    _extension_codes.update(codes)


def is_registered_extension_code(code: object) -> bool:
    return isinstance(code, ExtensionErrorCode) and _extension_codes.get(str(code)) is code


def registered_extension_codes() -> tuple[ExtensionErrorCode, ...]:
    return tuple(_extension_codes.values())
