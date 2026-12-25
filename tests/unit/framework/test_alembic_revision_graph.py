from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
import pytest

from agentflow_core._migration_imports import migration_imports
from agentflow_core.database.migration_plan import _target_script_directory
from agentflow_core.extensions.migrations import (
    ExtensionMigrationError,
    PendingRevision,
    build_migration_plan,
    pending_revisions,
    revision_backward_compatible,
    revision_compatible_after,
)

_ARTIFACT_REVIEW_REVISION = "0146_backfill_artifact_review_markers"
_DATABASE_TELEMETRY_REVISION = "0148_database_query_telemetry"
_ARTIFACT_REVIEW_MERGE_REVISION = "0149_merge_artifact_review_heads"
_PROMPT_CHIP_ICON_REVISION = "0147_prompt_chip_icons"
_PROMPT_CHIP_ICON_MERGE_REVISION = "0150_merge_prompt_chip_icon_heads"
_LEGACY_MONTHLY_SPEND_REVISION = "0182_llm_monthly_spend"
_CURRENT_ABOUT_USER_REVISION = "0182_move_about_user_into_current_user"
_MEMORY_METADATA_REVISION = "0183_remove_legacy_user_memory_snapshot_metadata"
# The exact-accounting stack now lands behind the whole deployed chain, whose
# tip is the snapshot-capture revision, rather than branching off Agent Lab.
_DEPLOYED_TIP_REVISION = "0210_snapshot_capture_reason"
_EXACT_COST_REVISION = "0211_exact_provider_cost_precision"
_EXECUTION_CHARGE_REVISION = "0212_execution_charges"
_BYO_PRICING_AUTHORIZATION_REVISION = "0213_byo_pricing_authorization"
_DEPLOYED_REVISION_IDS = (
    "0223_merge_recovery_reconciliation",
    "0223_maintenance_workload_budget",
)
_MEMORY_EMBEDDING_PROVENANCE_REVISION = "0242_memory_embedding_provenance"


def _script_directory() -> ScriptDirectory:
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    with migration_imports():
        script.get_heads()  # Populate Alembic's lazy revision map.
    return script


def _down_revisions(revision) -> tuple[str, ...]:
    down_revision = revision.down_revision
    if down_revision is None:
        return ()
    if isinstance(down_revision, tuple):
        return down_revision
    return (down_revision,)


def _ancestors(script: ScriptDirectory, revision_id: str) -> set[str]:
    pending = list(_down_revisions(script.get_revision(revision_id)))
    ancestors: set[str] = set()
    while pending:
        parent_id = pending.pop()
        if parent_id in ancestors:
            continue
        ancestors.add(parent_id)
        pending.extend(_down_revisions(script.get_revision(parent_id)))
    return ancestors


def test_alembic_has_single_head() -> None:
    assert len(_script_directory().get_heads()) == 1


def test_every_revision_declares_backward_compatibility() -> None:
    """Deploys migrate while the previous release serves only when every pending revision declares True."""
    undeclared = []
    for revision in _script_directory().walk_revisions():
        try:
            revision_backward_compatible(revision)
        except ExtensionMigrationError as exc:
            undeclared.append(str(exc))
    assert undeclared == []


def test_core_pending_revisions_carry_each_declaration() -> None:
    core = build_migration_plan([]).targets[0]

    pending = pending_revisions(core, ["0334_teams_thread_indexes"])

    assert [item for item in pending if item.revision == "0335_prompt_block_available"] == [
        PendingRevision(revision="0335_prompt_block_available", backward_compatible=False)
    ]
    assert [item for item in pending if item.revision == "0271_financial_projection_queue"] == [
        PendingRevision(revision="0271_financial_projection_queue", backward_compatible=False)
    ]
    assert [item for item in pending if item.revision == "0374_shared_alpha"] == [
        PendingRevision(revision="0374_shared_alpha", backward_compatible=False)
    ]
    assert [item for item in pending if item.revision == "0378_grant_canvas_artifacts_from_retired_tools"] == [
        PendingRevision(revision="0378_grant_canvas_artifacts_from_retired_tools", backward_compatible=True)
    ]
    assert [item for item in pending if item.revision == "0382_migrate_retired_canvas_skill_requirements"] == [
        PendingRevision(revision="0382_migrate_retired_canvas_skill_requirements", backward_compatible=False)
    ]
    assert [item for item in pending if item.revision == "0380_drop_kb_query_processor_config"] == [
        PendingRevision(revision="0380_drop_kb_query_processor_config", backward_compatible=False)
    ]
    assert [item for item in pending if item.revision == "0381_drop_reflection"] == [
        PendingRevision(revision="0381_drop_reflection", backward_compatible=False)
    ]
    assert [item for item in pending if item.revision == "0501_sandbox_mode_sugarbun"] == [
        PendingRevision(revision="0501_sandbox_mode_sugarbun", backward_compatible=False)
    ]
    assert pending[-1].revision == core.head
    assert pending_revisions(core, [core.head]) == ()


@pytest.mark.parametrize(
    "recorded,compatible", [("0508_tool_workspace_sharing", False), ("0509_unmap_lifecycle_flags", True)]
)
def test_lifecycle_drop_requires_maintenance_when_skipping_the_unmapping(recorded: str, compatible: bool) -> None:
    """Fails if old pods could still read the flags when a rolling deploy drops them."""
    pending = pending_revisions(build_migration_plan([]).targets[0], [recorded])
    revision = "0510_drop_lifecycle_flags"
    assert [item for item in pending if item.revision == revision] == [
        PendingRevision(revision=revision, backward_compatible=compatible)
    ]


_CONTRACT_REVISION = "0498_restore_legacy_lifecycle_columns"
_COMPATIBLE_AFTER_REVISION = "0497_knowledge_base_published_archived_at"


def _with_compatible_after(monkeypatch: pytest.MonkeyPatch, value: object) -> None:
    """Declare ``compatible_after`` on a real core revision, in the script directory the planner reads."""
    planner_directory = _target_script_directory(build_migration_plan([]).targets[0])
    with migration_imports():
        module = planner_directory.get_revision(_CONTRACT_REVISION).module
    monkeypatch.setattr(module, "compatible_after", value, raising=False)


@pytest.mark.parametrize(
    ("recorded", "compatible"),
    [
        pytest.param("0496_artifact_archived_at", False, id="named-revision-still-pending"),
        pytest.param(_COMPATIBLE_AFTER_REVISION, True, id="named-revision-already-applied"),
    ],
)
def test_compatible_after_makes_a_contract_rolling_only_where_the_named_revision_was_applied(
    monkeypatch: pytest.MonkeyPatch, recorded: str, compatible: bool
) -> None:
    """A database still behind the named revision is served by code that predates the unmapping."""
    _with_compatible_after(monkeypatch, _COMPATIBLE_AFTER_REVISION)
    core = build_migration_plan([]).targets[0]

    pending = pending_revisions(core, [recorded])

    assert [item for item in pending if item.revision == _CONTRACT_REVISION] == [
        PendingRevision(revision=_CONTRACT_REVISION, backward_compatible=compatible)
    ]


@pytest.mark.parametrize("value", [42, "", "0000_not_a_revision"])
def test_a_malformed_or_unknown_compatible_after_fails_the_plan(monkeypatch: pytest.MonkeyPatch, value: object) -> None:
    _with_compatible_after(monkeypatch, value)
    core = build_migration_plan([]).targets[0]

    with pytest.raises(ExtensionMigrationError, match="compatible_after"):
        pending_revisions(core, ["0496_artifact_archived_at"])


def test_no_revision_declares_a_malformed_compatible_after() -> None:
    for revision in _script_directory().walk_revisions():
        revision_compatible_after(revision)


@pytest.mark.parametrize(
    ("current", "pending"),
    [
        ("0225_funder_ledger_cutover", {"0223_maintenance_workload_budget"}),
        ("0223_maintenance_workload_budget", {"0224_funder_policy_changes", "0225_funder_ledger_cutover"}),
        (("0225_funder_ledger_cutover", "0223_maintenance_workload_budget"), set()),
    ],
)
def test_chat_release_joins_deployed_heads_without_replaying_applied_revisions(current, pending) -> None:
    revisions = [
        step.revision.revision for step in _script_directory()._upgrade_revs("0226_merge_chat_maintenance", current)
    ]
    assert revisions[-1] == "0226_merge_chat_maintenance"
    assert set(revisions[:-1]) == pending
    assert len(revisions) == len(pending) + 1


def test_recovery_role_upgrade_does_not_replay_deployed_migrations() -> None:
    revisions = [
        step.revision.revision
        for step in _script_directory()._upgrade_revs("0227_funder_recovery_role", "0226_merge_chat_maintenance")
    ]
    assert revisions == ["0227_funder_recovery_role"]


def test_deployed_recovery_reconciliation_revision_remains_in_current_history() -> None:
    script = _script_directory()

    assert "0223_merge_recovery_reconciliation" in {revision.revision for revision in script.walk_revisions()}, (
        "tenant databases are stamped at this revision; it must stay in the graph"
    )


@pytest.mark.parametrize("revision_id", _DEPLOYED_REVISION_IDS)
def test_deployed_revision_remains_in_current_history(revision_id: str) -> None:
    script = _script_directory()

    assert revision_id in {revision.revision for revision in script.walk_revisions()}, (
        f"tenant databases are stamped at {revision_id}; it must stay in the graph"
    )


def test_deployed_maintenance_revision_remains_immutable() -> None:
    """The forward cleanup must not rewrite the revision already run by dev."""
    script = _script_directory().get_revision("0223_maintenance_workload_budget")
    source = Path(script.path).read_text(encoding="utf-8")

    assert script.down_revision == "0223_merge_recovery_reconciliation"
    assert "ADD COLUMN IF NOT EXISTS maintenance_monthly_budget_usd NUMERIC(10, 2)" in source
    assert "tenant_config_maintenance_budget_check" in source
    assert '_WORKLOAD_INDEX = "llm_usage_events_named_workload_month_idx"' in source
    assert "CREATE INDEX CONCURRENTLY {_WORKLOAD_INDEX}" in source
    assert "ON llm_usage_events (tenant_name, agent_name, created_at DESC)" in source
    assert '_WORKLOAD_INDEX_PREDICATE = "agent_name IS NOT NULL AND agent_id IS NULL"' in source
    assert "WHERE {_WORKLOAD_INDEX_PREDICATE}" in source


def test_maintenance_schema_is_removed_by_a_forward_revision() -> None:
    cleanup = _script_directory().get_revision("0228_drop_maintenance_workload_budget")

    assert cleanup.down_revision == "0224_scoped_knowledge_base_ownership"

    from agentflow_core.database.migration_models import LLMUsageEvent, TenantConfigModel

    assert "maintenance_monthly_budget_usd" not in TenantConfigModel.__table__.c
    assert "llm_usage_events_named_workload_month_idx" not in {index.name for index in LLMUsageEvent.__table__.indexes}


@pytest.mark.parametrize(
    ("current", "pending"),
    [
        (
            "0221_merge_recovery_maintenance",
            [
                "0222_maintenance_claim_reconciliation",
                "0223_merge_recovery_reconciliation",
                "0224_funder_policy_changes",
            ],
        ),
        ("0222_maintenance_claim_reconciliation", ["0223_merge_recovery_reconciliation", "0224_funder_policy_changes"]),
        ("0223_merge_recovery_reconciliation", ["0224_funder_policy_changes"]),
    ],
)
def test_admission_upgrade_preserves_applied_recovery_revision_ids(current, pending) -> None:
    assert [
        step.revision.revision for step in _script_directory()._upgrade_revs("0225_funder_ledger_cutover", current)
    ] == [*pending, "0225_funder_ledger_cutover"]


@pytest.mark.parametrize(
    ("current", "pending"),
    [
        ("0219_usage_attempt_link", {"0220_maintenance_progress", "0220_funder_recovery"}),
        ("0220_maintenance_progress", {"0220_funder_recovery"}),
        ("0220_funder_recovery", {"0220_maintenance_progress"}),
        (("0220_maintenance_progress", "0220_funder_recovery"), set()),
    ],
)
def test_recovery_merge_applies_only_missing_branch_migrations(current, pending) -> None:
    script = _script_directory()
    revisions = [step.revision.revision for step in script._upgrade_revs("0221_merge_recovery_maintenance", current)]

    assert revisions[-1] == "0221_merge_recovery_maintenance"
    assert set(revisions[:-1]) == pending
    assert len(revisions) == len(pending) + 1


def test_exact_accounting_appends_to_the_deployed_chain_tip() -> None:
    script = _script_directory()

    assert _down_revisions(script.get_revision(_EXACT_COST_REVISION)) == (_DEPLOYED_TIP_REVISION,)
    assert _down_revisions(script.get_revision(_EXECUTION_CHARGE_REVISION)) == (_EXACT_COST_REVISION,)
    assert _down_revisions(script.get_revision(_BYO_PRICING_AUTHORIZATION_REVISION)) == (_EXECUTION_CHARGE_REVISION,)
    assert [
        step.revision.revision
        for step in script._upgrade_revs(_BYO_PRICING_AUTHORIZATION_REVISION, _DEPLOYED_TIP_REVISION)
    ] == [_EXACT_COST_REVISION, _EXECUTION_CHARGE_REVISION, _BYO_PRICING_AUTHORIZATION_REVISION]


def test_memory_embedding_provenance_appends_to_the_current_head() -> None:
    script = _script_directory()

    assert _down_revisions(script.get_revision(_MEMORY_EMBEDDING_PROVENANCE_REVISION)) == ("0241_zero_priced_bindings",)


def test_artifact_review_merge_runs_pending_backfill_after_database_telemetry() -> None:
    script = _script_directory()
    merge_revision = script.get_revision(_ARTIFACT_REVIEW_MERGE_REVISION)

    assert _down_revisions(merge_revision) == (
        _DATABASE_TELEMETRY_REVISION,
        _ARTIFACT_REVIEW_REVISION,
    )
    assert _ARTIFACT_REVIEW_REVISION not in _ancestors(script, _DATABASE_TELEMETRY_REVISION)

    upgrade_revisions = [
        step.revision.revision
        for step in script._upgrade_revs(_ARTIFACT_REVIEW_MERGE_REVISION, _DATABASE_TELEMETRY_REVISION)
    ]
    assert upgrade_revisions == [_ARTIFACT_REVIEW_REVISION, _ARTIFACT_REVIEW_MERGE_REVISION]


def test_prompt_chip_icon_merge_runs_pending_data_migration_after_artifact_review_merge() -> None:
    script = _script_directory()
    merge_revision = script.get_revision(_PROMPT_CHIP_ICON_MERGE_REVISION)

    assert _down_revisions(merge_revision) == (
        _ARTIFACT_REVIEW_MERGE_REVISION,
        _PROMPT_CHIP_ICON_REVISION,
    )
    assert _PROMPT_CHIP_ICON_REVISION not in _ancestors(script, _ARTIFACT_REVIEW_MERGE_REVISION)

    upgrade_revisions = [
        step.revision.revision
        for step in script._upgrade_revs(_PROMPT_CHIP_ICON_MERGE_REVISION, _ARTIFACT_REVIEW_MERGE_REVISION)
    ]
    assert upgrade_revisions == [_PROMPT_CHIP_ICON_REVISION, _PROMPT_CHIP_ICON_MERGE_REVISION]


def test_merge_revisions_do_not_reference_ancestor_and_descendant() -> None:
    script = _script_directory()

    for revision in script.walk_revisions():
        parents = _down_revisions(revision)
        if len(parents) < 2:
            continue

        for parent in parents:
            other_parent_ancestors = set().union(
                *(_ancestors(script, other_parent) for other_parent in parents if other_parent != parent)
            )
            assert parent not in other_parent_ancestors, (
                f"{revision.revision} lists {parent} as a merge parent, but it is an ancestor of another parent"
            )


def test_reused_0182_revision_remains_an_upgrade_path_for_legacy_databases() -> None:
    script = _script_directory()
    memory_metadata_revision = script.get_revision(_MEMORY_METADATA_REVISION)

    assert _down_revisions(memory_metadata_revision) == (
        _CURRENT_ABOUT_USER_REVISION,
        _LEGACY_MONTHLY_SPEND_REVISION,
    )
    assert [
        step.revision.revision
        for step in script._upgrade_revs(_MEMORY_METADATA_REVISION, _LEGACY_MONTHLY_SPEND_REVISION)
    ] == [
        _CURRENT_ABOUT_USER_REVISION,
        _MEMORY_METADATA_REVISION,
    ]
