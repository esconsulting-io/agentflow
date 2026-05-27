from pathlib import Path

import pytest

from framework import content_paths

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_validate_customer_content_paths_reports_missing_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(content_paths, "ADDITIONAL_CONTENT_PATHS", [str(tmp_path / "missing")])

    warnings = content_paths.validate_customer_content_paths()

    assert len(warnings) == 1
    assert "does not exist" in warnings[0]


def test_validate_customer_content_paths_reports_empty_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "content"
    root.mkdir()
    monkeypatch.setattr(content_paths, "ADDITIONAL_CONTENT_PATHS", [str(root)])

    warnings = content_paths.validate_customer_content_paths()

    assert len(warnings) == 1
    assert "contains no supported content subdirectories" in warnings[0]


def test_customer_roots_keep_supported_content_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "content"
    prompt_root = root / "prompts" / "static"
    prompt_root.mkdir(parents=True)
    monkeypatch.setattr(content_paths, "ADDITIONAL_CONTENT_PATHS", [str(root)])

    resolution = content_paths.resolve_customer_content_roots()

    assert resolution.roots == (root.resolve(),)
    assert resolution.warnings == ()
    assert content_paths.customer_prompt_roots() == [root.resolve() / "prompts"]
