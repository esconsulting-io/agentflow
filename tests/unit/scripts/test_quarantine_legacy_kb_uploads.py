from collections import Counter
from pathlib import Path
import sys

import pytest

from agentflow_core.knowledge.upload_staging import kb_upload_tenant_partition, resolve_kb_upload_dir
from agentflow_core.scripts.quarantine_legacy_kb_uploads import (
    classify_legacy_directories,
    main as quarantine_main,
    quarantine_orphans,
    resolve_tenants_for_run,
)


def test_quarantine_moves_only_ownerless_directories(tmp_path: Path) -> None:
    root = tmp_path / "knowledge_bases"
    active = root / "Active"
    orphan = root / "Deleted"
    active.mkdir(parents=True)
    orphan.mkdir()
    (orphan / "residual.pdf").write_text("legacy")

    rows = classify_legacy_directories(root, Counter({"Active": 1}), tenant_partitions=set())
    quarantine = tmp_path / "quarantine" / "change-1"
    moved = quarantine_orphans(rows, quarantine_root=quarantine)

    assert moved == ["Deleted"]
    assert active.is_dir()
    assert not orphan.exists()
    assert (quarantine / "Deleted" / "residual.pdf").read_text() == "legacy"


def test_quarantine_never_follows_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "knowledge_bases"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "Linked").symlink_to(outside, target_is_directory=True)

    rows = classify_legacy_directories(root, Counter(), tenant_partitions=set())

    assert rows[0]["status"] == "manual_review_symlink"


def test_quarantine_never_moves_current_layout_tenant_partition(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    current = resolve_kb_upload_dir(
        tenant="tenant-a",
        kb_id="11111111-1111-1111-1111-111111111111",
    )
    current.mkdir(parents=True)
    (current / "active.pdf").write_text("active")
    partition = kb_upload_tenant_partition("tenant-a")

    rows = classify_legacy_directories(
        tmp_path / "uploads" / "knowledge_bases",
        Counter(),
        tenant_partitions={partition},
    )
    quarantine = tmp_path / "quarantine" / "change-1"
    moved = quarantine_orphans(rows, quarantine_root=quarantine)

    assert moved == []
    assert rows[0]["status"] == "current_layout"
    assert (current / "active.pdf").read_text() == "active"


def test_apply_rejects_partial_tenant_selection() -> None:
    for explicit_tenants, env in ((["tenant-a"], {}), (None, {"TENANT_NAMES": "tenant-a"})):
        try:
            resolve_tenants_for_run(apply=True, explicit_tenants=explicit_tenants, env=env)
        except ValueError as exc:
            assert "full PostgreSQL discovery" in str(exc)
        else:
            raise AssertionError("partial tenant selection was accepted")


def test_apply_rejects_path_like_change_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        ["quarantine_legacy_kb_uploads.py", "--apply", "--change-id", "../../outside"],
    )

    with pytest.raises(SystemExit, match="2"):
        quarantine_main()


def test_unknown_hash_partition_requires_manual_review(tmp_path: Path) -> None:
    root = tmp_path / "knowledge_bases"
    unknown = root / ("a" * 64)
    unknown.mkdir(parents=True)

    rows = classify_legacy_directories(root, Counter(), tenant_partitions=set())

    assert rows[0]["status"] == "manual_review_unknown_partition"
