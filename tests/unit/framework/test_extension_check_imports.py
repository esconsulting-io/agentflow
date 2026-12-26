import json
from pathlib import Path

import pytest

from agentflow_core._legacy_names import old_name
from agentflow_core.extensions import check_imports

SETTINGS_MODULE = "agentflow_core.config.settings"

EXPORTS = {
    "agentflow_core.extensions": frozenset({"AgentFlowExtension"}),
    "agentflow_core.extensions.api.tools": frozenset({"tool"}),
}


def test_only_public_root_exports_pass() -> None:
    source = (
        "import json\n"
        "from agentflow_core.extensions import AgentFlowExtension\n"
        "from agentflow_core.extensions.api.tools import tool\n"
        "from agentflow_core.extensions.api.tools import _private\n"
        "from agentflow_core.extensions.api import tools\n"
        "from agentflow_core.config.settings import MAIN_AGENT_NAME\n"
        "import agentflow_core.plugins\n"
        "from demo.helpers import helper\n"
        "from importlib import import_module\n"
        "import_module('agentflow_core.bundled.tools.research')\n"
    )

    found = check_imports.private_core_imports(
        source, "demo/agent.py", exports=EXPORTS, own_packages=frozenset({"demo"})
    )

    assert [(item.line, item.module, item.symbol) for item in found] == [
        (4, "agentflow_core.extensions.api.tools", "_private"),
        (6, SETTINGS_MODULE, "MAIN_AGENT_NAME"),
        (7, "agentflow_core.plugins", "__module__"),
        (10, "agentflow_core.bundled.tools.research", "__module__"),
    ]


def _exceptions(tmp_path: Path, entries: list[dict[str, object]]) -> Path:
    path = tmp_path / "core-import-boundary.json"
    path.write_text(
        json.dumps({"version": 1, "reasons": {"installation_policy": "host config"}, "exceptions": entries}),
        encoding="utf-8",
    )
    return path


def test_exceptions_allow_recorded_sites_and_reject_stale_ones(tmp_path: Path) -> None:
    package = tmp_path / "demo"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "agent.py").write_text(
        "from agentflow_core.config.settings import MAIN_AGENT_NAME\n"
        "from agentflow_core.plugins import register\n"
        "from agentflow_core.extensions import AgentFlowExtension\n"
        "from agentflow_core.extensions.api.tools import tool\n",
        encoding="utf-8",
    )
    (package / "migrations").mkdir()
    (package / "migrations" / "0001.py").write_text("from agentflow_core.database import base\n", encoding="utf-8")
    exceptions = _exceptions(
        tmp_path,
        [
            {
                "path": "demo/agent.py",
                "module": SETTINGS_MODULE,
                "symbols": ["MAIN_AGENT_NAME"],
                "reason": "installation_policy",
            },
            {"path": "demo/gone.py", "module": SETTINGS_MODULE, "symbols": ["X"], "reason": "installation_policy"},
        ],
    )

    failures = check_imports.check([package], tmp_path, exceptions)

    assert len(failures) == 2
    assert failures[0].startswith("demo/agent.py:2 LAYER-3/core-import agentflow_core.plugins.register ")
    assert failures[1].endswith("stale exception demo/gone.py: agentflow_core.config.settings.X; remove it")


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        (
            {"module": "agentflow_core.app.extension_api", "symbols": ["x"], "reason": "installation_policy"},
            "not exception-eligible",
        ),
        ({"module": SETTINGS_MODULE, "symbols": ["x"], "reason": "undeclared"}, "is not declared"),
        ({"module": SETTINGS_MODULE, "symbols": [], "reason": "installation_policy"}, "lists no symbols"),
        ({"module": SETTINGS_MODULE, "symbols": ["x", "x"], "reason": "installation_policy"}, "duplicate symbol"),
    ],
)
def test_malformed_exceptions_fail(tmp_path: Path, entry: dict[str, object], problem: str) -> None:
    exceptions = _exceptions(tmp_path, [{"path": "demo/agent.py", **entry}])

    _, problems = check_imports.load_exceptions(exceptions, ["agentflow_core.app.extension_api"])

    assert len(problems) == 1
    assert problem in problems[0]


def test_hello_extension_example_uses_only_the_public_api() -> None:
    root = Path(__file__).resolve().parents[3]

    assert check_imports.check([root / "examples" / "hello_extension" / "hello_extension"], root, None) == []


def test_auth_and_scope_provider_registration_needs_no_exceptions(tmp_path: Path) -> None:
    package = tmp_path / "customer"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "extension.py").write_text(
        "from agentflow_core.extensions import (\n"
        "    AuthPrincipal,\n"
        "    AuthProvider,\n"
        "    ScopeOption,\n"
        "    ScopePath,\n"
        "    ScopeRef,\n"
        "    TenantMapping,\n"
        "    register_admin_auth_provider,\n"
        "    register_runtime_auth_provider,\n"
        "    register_scope_directory_provider,\n"
        "    register_scope_resolver,\n"
        "    register_tenant_mapping_provider,\n"
        ")\n"
        "from agentflow_core.plugins import register_admin_auth_provider as host_registry_import\n",
        encoding="utf-8",
    )

    failures = check_imports.check([package], tmp_path, None)

    assert len(failures) == 1
    assert failures[0].startswith("customer/extension.py:14 LAYER-3/core-import agentflow_core.plugins.")


def test_removed_public_name_has_replacement_even_with_exception(tmp_path: Path) -> None:
    legacy = old_name("agentflow_core.extensions")
    source = tmp_path / "demo.py"
    source.write_text(f"from {legacy} import AgentFlowExtension\n")
    exceptions = _exceptions(
        tmp_path,
        [{"path": source.name, "module": legacy, "symbols": ["AgentFlowExtension"], "reason": "installation_policy"}],
    )
    failures = check_imports.check([source], tmp_path, exceptions)
    assert len(failures) == 2
    assert failures[1].endswith("framework.extensions was removed. Use agentflow_core.extensions.")
