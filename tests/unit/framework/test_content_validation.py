import pytest

from framework import content_validation

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _empty_defaults(*, strict: bool = False) -> list[object]:
    assert isinstance(strict, bool)
    return []


def test_validate_and_summarize_includes_content_path_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(content_validation, "_count_prompt_blocks", lambda: (0, 0))
    monkeypatch.setattr(content_validation, "validate_customer_content_paths", lambda: ["missing customer root"])
    monkeypatch.setattr(content_validation, "load_artifact_defaults", _empty_defaults)
    monkeypatch.setattr(content_validation, "load_skill_defaults", _empty_defaults)
    monkeypatch.setattr(content_validation, "load_kb_templates", _empty_defaults)
    monkeypatch.setattr(content_validation.prompt_block_registry, "get_all_blocks", lambda: [])
    monkeypatch.setattr(content_validation, "_known_agent_names", lambda: {"MainAgent"})

    counts = content_validation.validate_and_summarize()

    assert counts.validation_warnings == ["missing customer root"]


def test_validate_and_summarize_strict_raises_on_content_path_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(content_validation, "_count_prompt_blocks", lambda: (0, 0))
    monkeypatch.setattr(content_validation, "validate_customer_content_paths", lambda: ["missing customer root"])
    monkeypatch.setattr(content_validation, "load_artifact_defaults", _empty_defaults)
    monkeypatch.setattr(content_validation, "load_skill_defaults", _empty_defaults)
    monkeypatch.setattr(content_validation, "load_kb_templates", _empty_defaults)
    monkeypatch.setattr(content_validation.prompt_block_registry, "get_all_blocks", lambda: [])
    monkeypatch.setattr(content_validation, "_known_agent_names", lambda: {"MainAgent"})

    with pytest.raises(ValueError, match="missing customer root"):
        content_validation.validate_and_summarize(strict=True)
