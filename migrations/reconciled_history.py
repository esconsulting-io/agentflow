"""Join two frozen historical migration lines without replaying duplicate DDL.

Seven migrations shipped the same executable code under different revision IDs.
Explicit hash-bound execution snapshots also freeze reviewed historical runtime dependencies.
Alembic must retain both IDs in its graph, but their schema operation happens once.
The stopped-question backfill is retired while its revision remains in the graph.
The manifest binds these exceptions to the reviewed immutable migration bytes.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterable, Iterator, Sequence
import hashlib
import importlib
import json
from pathlib import Path
from typing import Any

from alembic.runtime.migration import MigrationContext, RevisionStep
from alembic.script import Script, ScriptDirectory

_ROOT = Path(__file__).resolve().parent
_MANIFEST = json.loads((_ROOT / "reconciled_history_manifest.json").read_text())
_METADATA = {"revision", "down_revision", "branch_labels", "depends_on", "backward_compatible"}
_EXPERIMENT = "0274_experiment_origin"
_AGENT_CHAT = "0274_agent_run_conversation_origin"
_COMBINED_ORIGIN = "0301_experiment_origin"


def _verify(script: Script) -> None:
    expected = _MANIFEST["sha256"].get(script.revision)
    if expected is None or hashlib.sha256(Path(script.path).read_bytes()).hexdigest() != expected:
        raise RuntimeError(f"Shared-alpha migration {script.revision!r} differs from its frozen reconciliation input")


def frozen_upgrade_for_revision(revision_id: str) -> Callable[[], None] | None:
    """Return only the manifest's verified historical execution snapshot, never a runtime-import replacement."""
    frozen = _MANIFEST.get("frozen_executions", {}).get(revision_id)
    if frozen is None:
        return None
    if hashlib.sha256((_ROOT / frozen["source_path"]).read_bytes()).hexdigest() != _MANIFEST["sha256"][revision_id]:
        raise RuntimeError(f"Historical migration source changed: {revision_id}")
    for name, expected in frozen["files"].items():
        if hashlib.sha256((_ROOT / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError(f"Frozen migration execution dependency changed: {name}")
    return importlib.import_module(frozen["module"]).upgrade


def _verify_historical_dependencies(revision_id: str) -> None:
    for name, expected in _MANIFEST.get("execution_dependencies", {}).get(revision_id, {}).items():
        if hashlib.sha256((_ROOT / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError(f"Historical migration execution dependency changed: {name}")


def legacy_backward_compatible(script: Script) -> bool | None:
    """Undeclared immutable legacy migrations require a maintenance hold."""
    if script.revision not in _MANIFEST["legacy_revisions"]:
        return None
    _verify(script)
    return False


def _executable_body(script: Script) -> str:
    tree = ast.parse(Path(script.path).read_text())
    body = []
    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id in _METADATA for target in node.targets
        ):
            continue
        body.append(node)
    return ast.dump(ast.Module(body=body, type_ignores=[]))


def _applied_revisions(script: ScriptDirectory, heads: Sequence[str]) -> set[str]:
    applied: set[str] = set()
    pending = list(heads)
    while pending:
        revision_id = pending.pop()
        if revision_id in applied:
            continue
        revision = script.get_revision(revision_id)
        if revision is None:
            raise RuntimeError(f"Unknown recorded shared-alpha revision {revision_id!r}")
        applied.add(revision_id)
        for parents in (revision.down_revision, revision.dependencies):
            if isinstance(parents, str):
                pending.append(parents)
            elif parents:
                pending.extend(parents)
    return applied


def _record_revision_only(**_kwargs: Any) -> None:
    """Let Alembic record this revision without applying its original operation."""


def reconciled_steps(
    original: Callable[[Sequence[str], MigrationContext], Iterable[Any]],
) -> Callable[[Sequence[str], MigrationContext], Iterator[Any]]:
    """Wrap Alembic's supplied planner, retaining its normal version-row transactions."""

    def plan(heads: Sequence[str], migration_context: MigrationContext) -> Iterator[Any]:
        script: ScriptDirectory = migration_context.opts["script"]
        for revision_id in _MANIFEST["sha256"]:
            frozen = script.get_revision(revision_id)
            assert frozen is not None
            _verify(frozen)
        applied = _applied_revisions(script, heads)
        equivalents = {a: b for pair in _MANIFEST["equivalent_pairs"] for a, b in (pair, pair[::-1])}
        steps = list(original(heads, migration_context))
        frozen_upgrades: dict[str, Callable[[], None]] = {}
        # Reject the entire unsafe path before an earlier autocommit migration can change the database.
        for step in steps:
            if isinstance(step, RevisionStep) and step.is_upgrade:
                _verify_historical_dependencies(step.revision.revision)
                frozen_upgrade = frozen_upgrade_for_revision(step.revision.revision)
                if frozen_upgrade is not None:
                    frozen_upgrades[step.revision.revision] = frozen_upgrade
            if isinstance(step, RevisionStep) and not step.is_upgrade:
                revision_id = step.revision.revision
                if revision_id == "0374_shared_alpha":
                    raise RuntimeError(
                        "A shared alpha cannot be downgraded into divergent histories; "
                        "restore a verified backup instead"
                    )
                if revision_id in _MANIFEST["legacy_revisions"] or revision_id in equivalents:
                    raise RuntimeError("The reconciled alpha histories cannot be split by downgrading shared schema")
        for step in steps:
            if not isinstance(step, RevisionStep):
                yield step
                continue
            revision = step.revision
            revision_id = revision.revision
            if not step.is_upgrade:
                yield step
                continue
            counterpart_id = equivalents.get(revision_id)
            if revision_id == "0392_stopped_question_markers":
                step.migration_fn = _record_revision_only
            elif counterpart_id in applied:
                counterpart = script.get_revision(counterpart_id)
                assert counterpart is not None
                _verify(revision)
                _verify(counterpart)
                if _executable_body(revision) != _executable_body(counterpart):
                    raise RuntimeError(f"Shared-alpha revisions {revision_id} and {counterpart_id} are not equivalent")
                step.migration_fn = _record_revision_only
            elif revision_id == _EXPERIMENT and _COMBINED_ORIGIN in applied:
                _verify(revision)
                combined = script.get_revision(_COMBINED_ORIGIN)
                assert combined is not None
                _verify(combined)
                # The later constraint already admits both experiment and agent_chat.
                step.migration_fn = _record_revision_only
            elif revision_id == _AGENT_CHAT and _EXPERIMENT in applied:
                _verify(revision)
                experiment = script.get_revision(_EXPERIMENT)
                combined = script.get_revision(_COMBINED_ORIGIN)
                assert experiment is not None and combined is not None
                _verify(experiment)
                _verify(combined)
                # Do not temporarily exclude existing experiment conversations from the legacy line.
                step.migration_fn = combined.module.upgrade
            elif revision_id in frozen_upgrades:
                step.migration_fn = frozen_upgrades[revision_id]
            yield step
            applied.add(revision_id)

    return plan
