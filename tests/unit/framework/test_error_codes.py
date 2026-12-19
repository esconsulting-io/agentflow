"""The error-code registry: one owner and description per code, and namespaced extension codes (ERR-1, C25)."""

import re

import pytest

from framework import error_codes, extension_error_codes
from framework.error_codes import (
    ErrorCode,
    is_registered_error_code,
    registered_error_codes,
)
from framework.extension_error_codes import ExtensionErrorCode, define_error_code


@pytest.fixture
def isolated_extension_codes():
    saved = extension_error_codes.snapshot_extension_error_codes_for_testing()
    extension_error_codes.restore_extension_error_codes_for_testing({})
    yield
    extension_error_codes.restore_extension_error_codes_for_testing(saved)


def test_every_core_code_has_one_owner_and_a_description():
    values = [code.value for code in ErrorCode]

    assert len(values) == len(set(values))
    for code in ErrorCode:
        assert re.fullmatch(r"[a-z][a-z0-9_]*", code.owner), code
        assert code.description.strip() and code.description.endswith((".", "?", "!")), code
        assert "." not in code.value, f"{code.value}: dotted values are reserved for extension codes"


def test_core_codes_are_str_values_clients_compare_against():
    assert ErrorCode.NOT_FOUND == "not_found"
    assert ErrorCode("conflict") is ErrorCode.CONFLICT
    assert is_registered_error_code(ErrorCode.CONFLICT)
    assert not is_registered_error_code("conflict")


def test_extension_codes_are_namespaced_by_extension_id_and_registered_once(isolated_extension_codes):
    code = define_error_code("hello-extension", "greeting_unavailable", description="The greeting is unavailable.")

    assert isinstance(code, ExtensionErrorCode)
    assert code == "hello-extension.greeting_unavailable"
    assert (code.owner, code.description) == ("hello-extension", "The greeting is unavailable.")
    assert is_registered_error_code(code)
    assert any(entry.code == code and entry.owner == "hello-extension" for entry in registered_error_codes())
    with pytest.raises(ValueError, match="already defined"):
        define_error_code("hello-extension", "greeting_unavailable", description="Again.")


def test_an_unregistered_lookalike_extension_code_is_not_registered(isolated_extension_codes):
    define_error_code("hello-extension", "greeting_unavailable", description="The greeting is unavailable.")
    lookalike = ExtensionErrorCode("hello-extension.greeting_unavailable", "hello-extension", "Forged.")

    assert not is_registered_error_code(lookalike)


@pytest.mark.parametrize(
    ("extension_id", "name", "description", "match"),
    [
        ("Hello", "missing", "Missing.", "kebab-case"),
        ("hello.ext", "missing", "Missing.", "kebab-case"),
        ("hello", "Missing", "Missing.", "snake_case"),
        ("hello", "with.dot", "Missing.", "snake_case"),
        ("hello", "missing", "  ", "description"),
    ],
)
def test_define_error_code_rejects_malformed_codes(isolated_extension_codes, extension_id, name, description, match):
    with pytest.raises(ValueError, match=match):
        define_error_code(extension_id, name, description=description)


def test_registry_listing_is_sorted_and_covers_every_core_code(isolated_extension_codes):
    entries = registered_error_codes()

    assert [entry.code for entry in entries] == sorted(entry.code for entry in entries)
    assert {entry.code for entry in entries} == {code.value for code in ErrorCode}


def test_the_generic_code_rule_tracks_the_transitional_codes():
    from rules.err_1_generic_code import GENERIC_ERROR_CODE_NAMES

    assert {code.name for code in error_codes.TRANSITIONAL_GENERIC_CODES} == GENERIC_ERROR_CODE_NAMES


def test_every_error_code_reference_in_production_code_is_registered():
    """``ErrorCode.X`` with an undefined X fails only when that raise runs; catch it for the whole tree here."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    names = {code.name for code in ErrorCode}
    unknown = [
        f"{path.relative_to(root)}:{node.lineno} {node.attr}"
        for top in ("app", "framework", "agents", "tools", "artifacts", "connection_providers")
        for path in (root / top).rglob("*.py")
        if "ErrorCode" in (source := path.read_text(encoding="utf-8"))
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "ErrorCode"
        and not node.attr.startswith("_")
        and node.attr not in names
    ]

    assert unknown == []
