from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from framework.tools.jsdoc_tool_parser import JSDocToolParserError, parse_sandbox_tools_from_source
from framework.tools.sandbox.deno_argv import require_deno_executable
from framework.tools.sandbox.deno_discover import DenoValidationUnavailable, discover_exported_tools_from_source
from framework.tools.sandbox.import_policy import sandbox_import_restriction_flags

pytestmark = pytest.mark.unit

_DENO_DOC_PAYLOAD = {
    "version": 2,
    "nodes": {
        "file:///tmp/module.ts": {
            "symbols": [
                {
                    "name": "customer_echo",
                    "declarations": [
                        {
                            "declarationKind": "export",
                            "kind": "function",
                            "jsDoc": {
                                "doc": "Echo a value.",
                                "tags": [
                                    {"kind": "param", "name": "value", "doc": "Input value"},
                                    {
                                        "kind": "unsupported",
                                        "value": '@allowNet {string[]} ["api.example.com"]',
                                    },
                                ],
                            },
                            "def": {
                                "params": [{"kind": "identifier", "name": "value", "optional": False}],
                                "isAsync": True,
                            },
                        }
                    ],
                }
            ]
        }
    },
}


def test_discover_exported_tools_from_source_uses_deno_doc(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    module_path = tmp_path / "module.ts"
    module_path.write_text("export async function customer_echo(value) { return value; }", encoding="utf-8")

    completed = MagicMock()
    completed.returncode = 0
    completed.stdout = json.dumps(_DENO_DOC_PAYLOAD)
    completed.stderr = ""

    monkeypatch.setattr(
        "framework.tools.sandbox.deno_discover.require_deno_executable",
        lambda: "/usr/bin/deno",
    )

    captured_commands: list[list[str]] = []
    captured_kwargs: dict = {}

    def _fake_run(argv, **kwargs):
        captured_commands.append(argv)
        captured_kwargs.update(kwargs)
        if argv[1] == "lint":
            return MagicMock(returncode=0, stdout=json.dumps({"errors": [], "diagnostics": []}), stderr="")
        return completed

    monkeypatch.setattr(
        "framework.tools.sandbox.deno_discover.subprocess.run",
        _fake_run,
    )

    discovered = discover_exported_tools_from_source(module_path.read_text(encoding="utf-8"))
    assert discovered[0]["export_name"] == "customer_echo"
    assert captured_commands[0][:5] == ["/usr/bin/deno", "lint", "--json", "--no-config", "--deny-import"]
    assert captured_commands[0][5].endswith("module.ts")
    assert captured_commands[1][:3] == ["/usr/bin/deno", "doc", "--json"]
    doc_argv = captured_commands[1]
    import_map_index = doc_argv.index("--import-map")
    assert doc_argv[import_map_index - len(sandbox_import_restriction_flags()) : import_map_index] == (
        sandbox_import_restriction_flags()
    )
    assert doc_argv[import_map_index + 1].endswith("deno.json")
    assert doc_argv[import_map_index + 2].endswith("module.ts")
    assert "cwd" not in captured_kwargs


def test_discover_exported_tools_from_source_resolves_agentflow_sandbox_import() -> None:
    try:
        require_deno_executable()
    except FileNotFoundError:
        pytest.skip("Deno executable not available")

    source = (
        'import { integration } from "@agentflow/sandbox";\n'
        "/**\n"
        " * @description Echo a value.\n"
        " * @param value - Input value\n"
        " */\n"
        "export async function customer_echo(value) { return value; }\n"
    )

    discovered = discover_exported_tools_from_source(source, filename="module.js")
    assert discovered[0]["export_name"] == "customer_echo"


@pytest.mark.parametrize("filename", ["module.js", "module.mjs", "module.ts", "module.mts"])
@pytest.mark.parametrize("directive", ["", "// deno-lint-ignore-file\n"])
def test_discover_rejects_missing_function_body_brace(filename: str, directive: str) -> None:
    try:
        require_deno_executable()
    except FileNotFoundError:
        pytest.skip("Deno executable not available")

    source = directive + (
        "export function summarize_attendance(booked, attended) { return { booked, attended }; }\n"
        "export async function cancel_class(class_id, reason) {\n"
        "  return { class_id, cancelled: true, reason };\n"
    )

    with pytest.raises(JSDocToolParserError, match=r"JavaScript syntax error at line \d+, column \d+: Expected '}'"):
        parse_sandbox_tools_from_source(source, filename=filename)


def test_discover_validates_without_enforcing_style_typechecking_or_executing_source() -> None:
    try:
        require_deno_executable()
    except FileNotFoundError:
        pytest.skip("Deno executable not available")

    source = (
        "// deno-fmt-ignore-file\n"
        'const label: string = 123; throw new Error("Source must not execute during discovery");\n'
        "export function customer_echo(value) {debugger; return { value, label };}\n"
    )

    discovered = discover_exported_tools_from_source(source, filename="module.ts")
    assert [tool["export_name"] for tool in discovered] == ["customer_echo"]


def test_discover_requires_configured_deno_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    def _missing() -> str:
        raise FileNotFoundError(
            "Deno executable not found at '/opt/agentflow/bin/deno'. "
            "Set AGENTFLOW_DENO_PATH to the bundled Deno binary."
        )

    monkeypatch.setattr("framework.tools.sandbox.deno_discover.require_deno_executable", _missing)

    with pytest.raises(DenoValidationUnavailable, match="retry"):
        parse_sandbox_tools_from_source("export function add(a) { return a; }")


def test_parse_sandbox_tools_surfaces_deno_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(*_args, **_kwargs):
        completed = MagicMock()
        completed.returncode = 1
        completed.stdout = ""
        completed.stderr = "parse error at line 1"
        return completed

    monkeypatch.setattr("framework.tools.sandbox.deno_discover.require_deno_executable", lambda: "/usr/bin/deno")
    monkeypatch.setattr("framework.tools.sandbox.deno_discover.subprocess.run", _fail)

    with pytest.raises(JSDocToolParserError, match="parse error"):
        parse_sandbox_tools_from_source("export function broken( {}")
