from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_system_kb_reindex_workflow_uses_explicit_reindex_command() -> None:
    workflow = (PROJECT_ROOT / ".github/workflows/system-kb-reindex.yml").read_text(encoding="utf-8")

    assert "scripts/reindex_system_kbs.py" in workflow
    assert "scripts/migrate_tenants.py" not in workflow
    assert "scripts/sync_system_catalog.py" not in workflow


def test_system_kb_reindex_workflow_uses_env_for_dispatch_booleans() -> None:
    workflow = (PROJECT_ROOT / ".github/workflows/system-kb-reindex.yml").read_text(encoding="utf-8")
    reindex_step = workflow.split("- name: Reindex system KB sources", maxsplit=1)[1]

    assert "REINDEX_FORCE_REBUILD:" in workflow
    assert "REINDEX_CONTINUE_ON_ERROR:" in workflow
    assert "${{ github.event_name == 'workflow_dispatch' && inputs.force_rebuild || false }}" not in reindex_step
    assert "${{ github.event_name == 'workflow_dispatch' && inputs.continue_on_error || false }}" not in reindex_step
    assert 'if [ "${REINDEX_FORCE_REBUILD:-false}" = "true" ]; then' in reindex_step
    assert 'if [ "${REINDEX_CONTINUE_ON_ERROR:-false}" = "true" ]; then' in reindex_step


def test_system_kb_reindex_workflow_validates_manual_tenant_input() -> None:
    workflow = (PROJECT_ROOT / ".github/workflows/system-kb-reindex.yml").read_text(encoding="utf-8")

    assert "CONFIGURED_REINDEX_TENANTS: ${{ vars.SYSTEM_KB_REINDEX_TENANTS }}" in workflow
    assert "TENANT_NAMES: ${{ vars.SYSTEM_KB_REINDEX_TENANTS }}" not in workflow
    assert "REINDEX_TENANTS_INPUT:" in workflow
    assert "TENANT_NAMES: ${{ github.event_name == 'workflow_dispatch' && inputs.tenants" not in workflow
    assert "tenant_list_pattern='^[A-Za-z0-9_-]+([, ]+[A-Za-z0-9_-]+)*$'" in workflow
    assert "SYSTEM_KB_REINDEX_TENANTS must contain tenant names separated by commas or spaces." in workflow
    assert 'if [ -n "${CONFIGURED_REINDEX_TENANTS:-}" ]; then' in workflow
    assert "Tenant input must contain tenant names separated by commas or spaces." in workflow
    assert "tr '[:upper:]' '[:lower:]'" in workflow
    assert 'printf \'TENANT_NAMES=%s\\n\' "${normalized_tenants}" >> "$GITHUB_ENV"' in workflow


def test_publish_image_workflow_does_not_reindex_system_kbs() -> None:
    workflow = (PROJECT_ROOT / ".github/workflows/publish-image.yml").read_text(encoding="utf-8")

    assert "scripts/reindex_system_kbs.py" not in workflow
    assert "System KB Reindex" not in workflow
