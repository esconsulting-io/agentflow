from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_system_kb_reindex_is_not_owned_by_github_actions() -> None:
    assert not (PROJECT_ROOT / ".github/workflows/system-kb-reindex.yml").exists()


def test_publish_image_workflow_does_not_reindex_system_kbs() -> None:
    workflow = (PROJECT_ROOT / ".github/workflows/publish-image.yml").read_text(encoding="utf-8")

    assert "scripts/reindex_system_kbs.py" not in workflow
    assert "System KB Reindex" not in workflow
