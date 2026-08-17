from pathlib import Path

import pytest

from framework import content_paths
from framework.extensions import AgentFlowExtension
from framework.extensions.registry import LoadedExtension, extension_registry

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def restore_extension_registry():
    snapshot = extension_registry.snapshot()
    try:
        yield
    finally:
        extension_registry.restore(snapshot)


def test_extension_roots_come_from_loaded_descriptor(tmp_path: Path) -> None:
    root = tmp_path / "content"
    prompt_root = root / "prompts" / "static"
    prompt_root.mkdir(parents=True)
    descriptor = AgentFlowExtension(id="customer", version="1.0.0", content_root=root.resolve())
    extension_registry.register(LoadedExtension(module_name="customer.extension", descriptor=descriptor))

    resolution = content_paths.resolve_extension_content_roots()

    assert resolution.roots == (root.resolve(),)
    assert resolution.warnings == ()
    assert content_paths.extension_prompt_roots() == [root.resolve() / "prompts"]
    assert content_paths.validate_content_paths() == []


def test_base_content_path_errors_on_missing_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(content_paths, "AGENTFLOW_BASE_CONTENT_PATHS", [str(tmp_path / "missing")])

    with pytest.raises(ValueError, match="AGENTFLOW_BASE_CONTENT_PATHS entry does not exist"):
        content_paths.resolve_base_content_roots()


def test_base_roots_keep_supported_content_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "content"
    skill_root = root / "skills" / "analysis"
    skill_root.mkdir(parents=True)
    monkeypatch.setattr(content_paths, "AGENTFLOW_BASE_CONTENT_PATHS", [str(root)])

    resolution = content_paths.resolve_base_content_roots()

    assert resolution.roots == (root.resolve(),)
    assert resolution.warnings == ()
    assert content_paths.base_skill_roots() == [root.resolve() / "skills"]
