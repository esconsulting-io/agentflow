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


@pytest.fixture(autouse=True)
def reset_base_content_dirs():
    content_paths._base_content_dirs.cache_clear()
    yield
    content_paths._base_content_dirs.cache_clear()


def test_extension_roots_come_from_loaded_descriptor(tmp_path: Path) -> None:
    root = tmp_path / "content"
    prompt_root = root / "prompts" / "static"
    prompt_root.mkdir(parents=True)
    descriptor = AgentFlowExtension(id="customer", version="1.0.0", content_root=root.resolve())
    extension_registry.register(LoadedExtension(module_name="customer.extension", descriptor=descriptor))

    assert content_paths.extension_content_roots("prompts") == (root.resolve() / "prompts",)


def test_base_content_path_errors_on_missing_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(content_paths, "AGENTFLOW_BASE_CONTENT_PATHS", [str(tmp_path / "missing")])

    with pytest.raises(ValueError, match="AGENTFLOW_BASE_CONTENT_PATHS entry does not exist"):
        content_paths.base_content_roots("prompts")


def test_base_roots_keep_supported_content_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "content"
    skill_root = root / "skills" / "analysis"
    skill_root.mkdir(parents=True)
    monkeypatch.setattr(content_paths, "AGENTFLOW_BASE_CONTENT_PATHS", [str(root)])

    assert content_paths.base_content_roots("skills") == (root.resolve() / "skills",)
