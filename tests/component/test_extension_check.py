"""Exercise real discovery in isolated processes so imports and global registrations cannot leak."""

import os
from pathlib import Path

from tests.fixtures.fast_child import run_fast_child

_ROOT = Path(__file__).resolve().parents[2]


def _check(tmp_path: Path, modules: str):
    return run_fast_child(
        "-m",
        "agentflow_core.bootstrap.check_extensions",
        warm=False,
        cwd=_ROOT,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(map(str, (tmp_path, _ROOT / "examples/hello_extension"))),
            "AGENTFLOW_EXTENSION_MODULES": modules,
            "AGENTFLOW_BASE_CONTENT_PATHS": "",
            "AGENTFLOW_DEFAULT_CONTENT_ENABLED": "true",
        },
        timeout=180,
    )


def test_example_and_replaced_skill_pass(tmp_path: Path) -> None:
    skill = tmp_path / "content/skills/deep-research"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\ndescription: Alternate research instructions\n---\nResearch carefully.")
    (tmp_path / "alternate.py").write_text("""
from pathlib import Path
from agentflow_core.extensions import AgentFlowExtension, register_scope_resolver
from agentflow_core.extensions import ConversationScopePolicy, PersonalScopePolicy

class Declared(ConversationScopePolicy, PersonalScopePolicy):
    async def resolve_scope_path(self, **kwargs): return None
    def conversation_read_scope(self, **kwargs): return "exact"
    def authorize_personal_scope(self, **kwargs): pass
    def require_personal_scope_partition(self, **kwargs): pass

extension = AgentFlowExtension(
    id="alternate", version="1.0.0", content_root=Path(__file__).parent / "content",
    requires_core=">=9999", register=lambda: register_scope_resolver("declared", Declared())
)
""")
    result = _check(tmp_path, "hello_extension.extension,alternate")
    assert result.returncode == 0, result.stderr
    assert (
        "Extension hello-extension 0.1.0\n  Added: 1 KB template, 1 agent, 1 artifact, 1 prompt, 1 skill, 1 tool"
        in result.stdout
    )
    assert "Replaced: skill 'deep-research' by the earlier framework skill" in result.stdout
    assert "Warning: Extension alternate requires Core >=9999," in result.stdout
    assert "Not used:" not in result.stdout
    assert (
        result.stdout.count(
            "Warning: scope_resolver provider 'declared' is inactive. "
            "Set AGENTFLOW_SCOPE_RESOLVER_PROVIDER=declared to select it."
        )
        == 1
    )


def test_unused_declarations_fail_without_exposing_settings(tmp_path: Path) -> None:
    chart = tmp_path / "content/artifacts/chart"
    chart.mkdir(parents=True)
    (chart / "ARTIFACT.py").write_text("raise AssertionError('Core must keep its own chart')")
    for filename in ("VIEWS.a2mdx", "helpers.py", "README.md", ".DS_Store"):
        (chart / filename).write_text("private-value")
    (tmp_path / "misconfigured.py").write_text("""
from pathlib import Path
from agentflow_core.extensions import AgentFlowExtension, register_scope_directory_provider, register_scope_resolver

class Directory:
    scope_levles = ["private-value"]
    async def list_scope_options(self, **kwargs): return ()

class Resolver:
    async def resolve_scope_path(self, **kwargs): return None
    def conversation_read_scope(self): pass
    def authorize_personal_scope(self): pass
    def require_personal_scope_partition(self): pass
    def helper(self): pass

class Legacy:
    reads = 0
    async def list_scope_options(self, **kwargs): return ()
    @property
    def scope_levels(self):
        self.reads += 1
        if self.reads > 1:
            raise RuntimeError("private-value")
        return [{"scope_type": "region"}, {"label": "private-value"}]

class Broken:
    async def list_scope_options(self, **kwargs): return ()
    @property
    def levels(self): raise ValueError("private-value")

def register():
    register_scope_resolver("resolver", Resolver())
    register_scope_directory_provider("directory", Directory())
    register_scope_directory_provider("broken", Broken())
    register_scope_directory_provider("legacy", Legacy())

extension = AgentFlowExtension(
    id="probe", version="1.0.0", register=register, content_root=Path(__file__).parent/"content"
)
""")
    result = _check(tmp_path, "misconfigured")
    assert result.returncode == 1, result.stderr
    output = result.stdout
    assert output.count("Extension probe 1.0.0") == 1
    assert output.count("Not used:") == 8
    assert "1 scope level" in output
    assert "Legacy.scope_levels[1] is unreadable" in output
    assert "artifact 'chart' already exists. Rename yours" in output
    assert "Core does not use artifact file 'chart'/'VIEWS.a2mdx'" in output
    assert "Directory.scope_levels is missing or unreadable. Declare" in output
    assert "Broken declarations are unreadable" in output
    assert "Resolver.conversation_read_scope is ignored. Inherit ConversationScopePolicy" in output
    for method in ("authorize_personal_scope", "require_personal_scope_partition"):
        assert f"Resolver.{method} is ignored. Inherit PersonalScopePolicy" in output
    assert "private-value" not in output + result.stderr
    assert str(tmp_path) not in output


def test_registration_failure_reports_redacted_cause(tmp_path: Path) -> None:
    (tmp_path / "missing_dependency.py").write_text("""
from agentflow_core.extensions import AgentFlowExtension

def register():
    raise ModuleNotFoundError("No module named 'example_package' api_key=private-value")

extension = AgentFlowExtension(id="missing-dependency", version="1.0.0", register=register)
""")
    result = _check(tmp_path, "missing_dependency")
    assert result.returncode == 2
    assert "Failed to register AgentFlow extension 'missing-dependency'" in result.stderr
    assert "ModuleNotFoundError: No module named 'example_package'" in result.stderr
    assert "private-value" not in result.stdout + result.stderr


def test_unexpected_failure_reports_only_exception_type(tmp_path: Path) -> None:
    artifact = tmp_path / "content/artifacts/probe"
    artifact.mkdir(parents=True)
    (artifact / "ARTIFACT.py").write_text("raise ValueError('private-value')")
    (tmp_path / "broken_artifact.py").write_text("""
from pathlib import Path
from agentflow_core.extensions import AgentFlowExtension

extension = AgentFlowExtension(id="broken-artifact", version="1.0.0", content_root=Path(__file__).parent / "content")
""")
    result = _check(tmp_path, "broken_artifact")
    assert result.returncode == 2
    assert "ValueError" in result.stderr
    assert "private-value" not in result.stdout + result.stderr


def test_invalid_packaged_view_reports_owner_and_line(tmp_path: Path) -> None:
    artifact = tmp_path / "content/artifacts/probe"
    artifact.mkdir(parents=True)
    (artifact / "ARTIFACT.py").write_text("raise AssertionError('invalid view registered')")
    (artifact / "VIEW.a2mdx").write_text('@surface demo\n\n@root\n<Column id="root">\n<Unknown id="x" />\n</Column>')
    (artifact / "EXAMPLE.json").write_text('{"key":"private-value"}')
    (tmp_path / "invalid_view.py").write_text("""
from pathlib import Path
from agentflow_core.extensions import AgentFlowExtension

extension = AgentFlowExtension(id="view-pack", version="1.0.0", content_root=Path(__file__).parent / "content")
""")
    result = _check(tmp_path, "invalid_view")
    assert result.returncode == 2
    assert "Extension 'view-pack', artifact 'probe'" in result.stderr
    assert "VIEW.a2mdx:5" in result.stderr
    assert "component 'Unknown'" in result.stderr
    assert "private-value" not in result.stdout + result.stderr


def test_cache_coverage_warns_without_recording_provider(tmp_path, monkeypatch):
    from agentflow_core.extensions.api.testing import check_extension

    (tmp_path / "cache_dates.py").write_text("""
from datetime import date
from agentflow_core.extensions import AgentFlowExtension

def setup(af):
    af.budgets.scoped_cache_coverage("places", recorded_since=date(2026, 3, 1))

extension = AgentFlowExtension(id="cache-dates", version="1.0.0", setup=setup)
""")
    warning = "Scoped cache coverage requires a primary budget context provider. Reports will be unavailable."
    result = _check(tmp_path, "cache_dates")
    assert result.returncode == 0, result.stderr
    assert warning in result.stdout
    monkeypatch.syspath_prepend(str(tmp_path))
    assert check_extension("cache_dates").warnings == (warning,)
