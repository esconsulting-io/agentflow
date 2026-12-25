"""MIG-2 to MIG-5: lint core Alembic revisions above the frozen watermark (was ``scripts/check_migrations.py``).

History up to the watermark is grandfathered: its bytes are hash-locked (``migrations/versions.lock``) and never
change, so these rules read only revisions numbered above ``WATERMARK``. Every newer revision must:

- MIG-2/naming: live in ``NNNN_<slug>.py`` whose stem is its revision id, with a unique number and one string
  ``down_revision`` (history above the watermark is linear). A whole-tree ``Script`` (numbers must be unique).
- MIG-3/downgrade: have a ``downgrade()`` that is a real inverse or raises ``IrreversibleMigration(reason)``.
- MIG-4/online-index: build indexes on existing tables ``CONCURRENTLY`` (``migrations.online_index_v1``).
- MIG-4/timeout: never set ``lock_timeout``/``statement_timeout``; the operator envelope in ``migrations/env.py``
  owns them.
- MIG-5/imports: never import ``framework``, ``app``, ``config`` or ``tools``, even inside a function. Shared helper
  modules (``migrations/*.py``, imported by revisions and hash-locked with them) are linted at every revision number,
  because a helper's live import changes what historical revisions compute. The Alembic runner modules in
  ``RUNNER_MODULES`` are exempt: no revision imports them, and they read operator settings and ORM metadata.
- MIG-5/hot-table: never ``UPDATE``/``DELETE`` a hot table in one statement; pass the statement to
  ``migrations.backfill_v1.run_batched`` (keyset batches, each committed on its own), ideally in its own revision.
- MIG-5/retired-helper: a revision after ``RETIRED_HELPERS``' cut-over revision in the chain (``down_revision`` order,
  not file number) never imports that frozen helper; it imports its successor. A whole-tree ``Script``.

Waivers. The old ``# migration-lint: allow <RULE> <reason>`` pragma is still read, but it cannot name a case, so on
these blocking rules it is debt and fails. No revision in ``migrations/versions/`` carries one (the gate landed at
the watermark and nothing above it needed an exception), so no history had to be grandfathered beyond the watermark
scope itself. A new revision with a genuine exception names one of the cases a rule declares:
``# allow[MIG-4/online-index:empty-table]: <why>``.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path
import re

from agentflow_core._legacy_names import new_name
from rules.engine.api import Finding, Rule, Scope, Script, SourceFile, Visitor
from rules.engine.repo import Repo

VERSIONS = "agentflow_core/migrations/versions"
# Revisions numbered at or below this are frozen history and are not linted.
WATERMARK = 453
# Tables that grow with traffic (agentflow_core/database/table_lifecycle.py growth classes; see migrations/README.md).
HOT_TABLES = (
    # one or more rows per provider request
    "llm_usage_events",
    "llm_request_snapshots",
    "provider_attempt_evidence",
    "provider_attempt_transitions",
    "funder_attempt_bindings",
    # one or more rows per conversation turn or agent run
    "conversations",
    "conversation_parts",
    "conversation_runs",
    "execution_metrics",
    "memories",
    "tool_operation_receipts",
    # one row per scheduler tick or background job
    "scheduled_job_executions",
    "batch_jobs",
    "batch_job_items",
    # knowledge-base content
    "kb_documents",
    "kb_chunks",
    # inbound integration traffic and uploads
    "slack_event_receipts",
    "attachments",
)
# Merged, hash-locked revisions that rewrite a table which only joined HOT_TABLES after they merged (CQ-090 grew the
# list from 4 to 18 tables). Their bytes cannot change to carry a waiver, so each (revision, table) pair is listed here
# with its waiver case; the set is closed: a new revision names its case on the statement instead.
HOT_TABLE_HISTORY = {
    # downgrade(): labels only the batch jobs the newer release wrote without a tenant key (bounded-rows).
    ("0479_drop_tenant_labels", "batch_jobs"),
}
# A hot-table statement passed (as the second argument or ``statement=``) to one of these calls is batched.
BATCHED_REWRITE_CALLS = frozenset({"backfill_v1.run_batched", "run_batched"})
FORBIDDEN_IMPORT_ROOTS = frozenset({"agentflow_core", "framework", "app", "config", "tools"})

SCOPE = Scope(include=(f"{VERSIONS}/*.py",))
# Alembic runner modules: env.py and connection_envelope.py read operator settings, schema_contract.py reads ORM
# metadata for autogenerate. No revision or helper imports them, so their imports never change a revision's effect.
RUNNER_MODULES = ("env.py", "connection_envelope.py", "schema_contract.py")
IMPORTS_SCOPE = Scope(
    include=(f"{VERSIONS}/*.py", "agentflow_core/migrations/*.py"),
    exclude=tuple(f"agentflow_core/migrations/{name}" for name in RUNNER_MODULES),
)

_NUMBER = re.compile(r"^(\d{4})")
_FILENAME = re.compile(r"^(\d{4})_[a-z0-9_]+$")
_SQL_INDEX = re.compile(
    r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+(?P<concurrently>CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?\S+\s+ON\s+"
    r"(?:ONLY\s+)?(?:public\.)?(?P<table>\w+)",
    re.IGNORECASE,
)
_SQL_CREATE_TABLE = re.compile(
    r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:public\.)?(?P<table>\w+)", re.IGNORECASE
)
_SQL_TIMEOUT = re.compile(r"\b(?:lock_timeout|statement_timeout)\b", re.IGNORECASE)
_SQL_HOT_WRITE = re.compile(
    r"\b(?:UPDATE|DELETE\s+FROM)\s+(?:ONLY\s+)?(?:public\.)?(?P<table>" + "|".join(HOT_TABLES) + r")\b",
    re.IGNORECASE,
)

NAMING = "MIG-2/naming"
DOWNGRADE = "MIG-3/downgrade"
ONLINE_INDEX = "MIG-4/online-index"
TIMEOUT = "MIG-4/timeout"
IMPORTS = "MIG-5/imports"
HOT_TABLE = "MIG-5/hot-table"
RETIRED_HELPER = "MIG-5/retired-helper"

# Frozen helpers a schema change made unusable: helper -> (the revision that broke it, its successor). Revisions after
# that revision in the chain must import the successor.
RETIRED_HELPERS = {
    "agentflow_core.migrations.model_retirement": (
        "0480_drop_legacy_lifecycle_columns",
        "agentflow_core.migrations.model_retirement_v2",
    ),
}


def revision_number(path: str) -> int | None:
    match = _NUMBER.match(Path(path).stem)
    return int(match.group(1)) if match else None


def above_watermark(path: str) -> bool:
    number = revision_number(path)
    return number is None or number > WATERMARK


# --------------------------------------------------------------------------------------------- helpers


def _module_assignments(tree: ast.Module) -> dict[str, ast.expr]:
    values: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    values[target.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            values[node.target.id] = node.value
    return values


def _strings(tree: ast.AST) -> list[tuple[int, str]]:
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.append((node.lineno, node.value))
        elif isinstance(node, ast.JoinedStr):
            text = "".join(str(v.value) if isinstance(v, ast.Constant) else "{}" for v in node.values)
            found.append((node.lineno, text))
    return found


def _is_empty_body(body: list[ast.stmt]) -> bool:
    for statement in body:
        if isinstance(statement, ast.Pass):
            continue
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant):
            continue  # docstring or `...`
        return False
    return True


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return f"{func.value.id}.{func.attr}"
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _arg(node: ast.Call, index: int, keyword: str) -> ast.expr | None:
    for kw in node.keywords:
        if kw.arg == keyword:
            return kw.value
    return node.args[index] if len(node.args) > index else None


def _literal(node: ast.expr | None) -> object:
    try:
        return ast.literal_eval(node) if node is not None else None
    except ValueError:
        return None


# ------------------------------------------------------------------------------------------- per rule


def naming(path: str, tree: ast.Module) -> Iterator[tuple[int, str]]:
    name = Path(path).name
    stem = Path(path).stem
    if not _FILENAME.match(stem):
        yield 1, f"file name {name!r} is not NNNN_<lowercase_slug>.py"
    assignments = _module_assignments(tree)
    revision = _literal(assignments.get("revision"))
    if revision != stem:
        yield 1, f"revision id {revision!r} does not equal the file stem {stem!r}"
    down_revision = _literal(assignments.get("down_revision"))
    if not isinstance(down_revision, str):
        line = assignments["down_revision"].lineno if "down_revision" in assignments else 1
        yield line, f"down_revision must be one revision id string, got {down_revision!r}"


def downgrade(tree: ast.Module) -> Iterator[tuple[int, str]]:
    function = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "downgrade"), None)
    if function is None:
        yield 1, "revision has no downgrade()"
    elif _is_empty_body(function.body):
        yield function.lineno, "downgrade() does nothing"
    else:
        for node in ast.walk(function):
            if isinstance(node, ast.Raise) and node.exc is not None:
                raised = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
                if getattr(raised, "id", None) == "NotImplementedError":
                    yield node.lineno, "downgrade() still raises the scaffold's NotImplementedError"


def imports(tree: ast.Module) -> Iterator[tuple[int, str]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules = [node.module]
        else:
            continue
        for module in modules:
            if module == "agentflow_core.migrations" or module.startswith("agentflow_core.migrations."):
                continue
            if module.split(".")[0] in FORBIDDEN_IMPORT_ROOTS:
                yield node.lineno, f"imports live code {module!r}"


def _created_tables(tree: ast.Module) -> set[str]:
    """Tables this revision creates: they may be indexed without CONCURRENTLY."""
    created: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node).endswith("create_table"):
            name = _literal(_arg(node, 0, "table_name"))
            if isinstance(name, str):
                created.add(name)
    for _, text in _strings(tree):
        created.update(match.group("table").lower() for match in _SQL_CREATE_TABLE.finditer(text))
    return created


def online_index(tree: ast.Module) -> Iterator[tuple[int, str]]:
    created = _created_tables(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _call_name(node) not in {"op.create_index", "create_index"}:
            continue
        concurrently = next((kw for kw in node.keywords if kw.arg == "postgresql_concurrently"), None)
        if concurrently is not None and _literal(concurrently.value) is True:
            continue
        table = _literal(_arg(node, 1, "table_name"))
        if isinstance(table, str) and table in created:
            continue
        yield node.lineno, f"op.create_index on existing table {table!r} is not concurrent"
    for line, text in _strings(tree):
        for match in _SQL_INDEX.finditer(text):
            if not match.group("concurrently") and match.group("table").lower() not in created:
                yield line, f"CREATE INDEX on existing table {match.group('table')!r} is not CONCURRENTLY"


def timeout(tree: ast.Module) -> Iterator[tuple[int, str]]:
    for line, text in _strings(tree):
        if _SQL_TIMEOUT.search(text):
            yield line, "sets lock_timeout/statement_timeout inside a revision"


def _batched_strings(tree: ast.Module) -> set[int]:
    """ids of the string nodes handed to ``backfill_v1.run_batched`` as its statement."""
    batched: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node) in BATCHED_REWRITE_CALLS:
            statement = _arg(node, 1, "statement")
            if statement is not None:
                batched.update(
                    id(child) for child in ast.walk(statement) if isinstance(child, ast.Constant | ast.JoinedStr)
                )
    return batched


def hot_table(tree: ast.Module, revision: str = "") -> Iterator[tuple[int, str]]:
    batched = _batched_strings(tree)
    for node in ast.walk(tree):
        if id(node) in batched:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            line, text = node.lineno, node.value
        elif isinstance(node, ast.JoinedStr):
            line, text = (
                node.lineno,
                "".join(str(v.value) if isinstance(v, ast.Constant) else "{}" for v in node.values),
            )
        else:
            continue
        for match in _SQL_HOT_WRITE.finditer(text):
            if (revision, match.group("table").lower()) in HOT_TABLE_HISTORY:
                continue
            yield line, f"rewrites hot table {match.group('table')!r} in one statement"


def _per_file(lint):
    def check(file: SourceFile) -> Iterator[tuple[int, str]]:
        if above_watermark(file.path):
            yield from lint(file.tree)

    return check


def _hot_table_check(file: SourceFile) -> Iterator[tuple[int, str]]:
    if above_watermark(file.path):
        yield from hot_table(file.tree, Path(file.path).stem)


def naming_findings(repo: Repo) -> Iterator[Finding]:
    """MIG-2/naming over every revision above the watermark, plus numbers used twice."""
    seen: dict[int, str] = {}
    for path in repo.files(SCOPE):
        if not above_watermark(path):
            continue
        for line, message in naming(path, repo.source(path).tree):
            yield Finding(NAMING, path, line, message)
        number = revision_number(path)
        if number is not None:
            if number in seen:
                yield Finding(NAMING, path, 1, f"number {number:04d} is also used by {seen[number]}")
            seen[number] = Path(path).name


def _parents(tree: ast.Module) -> tuple[str | None, tuple[str, ...]]:
    assignments = _module_assignments(tree)
    revision = _literal(assignments.get("revision"))
    parent = _literal(assignments.get("down_revision"))
    if isinstance(parent, str):
        parents: tuple[str, ...] = (parent,)
    elif isinstance(parent, tuple | list):
        parents = tuple(p for p in parent if isinstance(p, str))
    else:
        parents = ()
    return (revision if isinstance(revision, str) else None), parents


def _descendants(chain: dict[str, tuple[str, ...]], root: str) -> set[str]:
    children: dict[str, list[str]] = {}
    for revision, parents in chain.items():
        for parent in parents:
            children.setdefault(parent, []).append(revision)
    found: set[str] = set()
    pending = list(children.get(root, ()))
    while pending:
        revision = pending.pop()
        if revision not in found:
            found.add(revision)
            pending.extend(children.get(revision, ()))
    return found


def _imported_modules(tree: ast.Module) -> Iterator[tuple[int, str]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            yield node.lineno, node.module
            for alias in node.names:
                yield node.lineno, f"{node.module}.{alias.name}"


def retired_helper_findings(repo: Repo) -> Iterator[Finding]:
    """MIG-5/retired-helper: revisions after a helper's cut-over revision in the chain import its successor."""
    trees: dict[str, tuple[str, ast.Module]] = {}
    chain: dict[str, tuple[str, ...]] = {}
    for path in repo.files(SCOPE):
        tree = repo.source(path).tree
        revision, parents = _parents(tree)
        if revision is not None:
            trees[revision] = (path, tree)
            chain[revision] = parents
    for helper, (cut_over, successor) in RETIRED_HELPERS.items():
        for revision in sorted(_descendants(chain, cut_over)):
            path, tree = trees[revision]
            for line, module in _imported_modules(tree):
                if new_name(module) == helper:
                    yield Finding(
                        RETIRED_HELPER,
                        path,
                        line,
                        f"imports frozen {helper!r}, which cannot run after {cut_over}; use {successor}",
                    )


_HISTORY = (
    f"Revisions numbered at or below {WATERMARK:04d} are frozen, hash-locked history (migrations/versions.lock): "
    "their bytes never change, so they are out of scope rather than waived."
)

RULES = [
    Rule(
        id=NAMING,
        title="revision file name, id and parent",
        detector=Script(naming_findings),
        scope=SCOPE,
        waivers="none",
        fix=(
            "Create revisions with `make db-new-migration MSG=...` (scripts/new_migration.py): `NNNN_<slug>.py`, "
            "stem == revision id, next number after the single head, one string down_revision."
        ),
        example="agentflow_core/migrations/versions/0455_question_set_create_keys.py",
        rationale=(
            "One numbered file per revision, named after its id, with one parent keeps history linear: two heads or "
            "a reused number strand tenants mid-upgrade. " + _HISTORY
        ),
    ),
    Rule(
        id=DOWNGRADE,
        title="downgrade() that does nothing",
        detector=Visitor(_per_file(downgrade)),
        scope=SCOPE,
        fixtures="mig_lint_downgrade",
        fix=(
            'Write the inverse, or `raise IrreversibleMigration("<why>")` from agentflow_core.migrations.irreversible. '
            "A bare `pass` downgrade strands self-hosters who roll back."
        ),
        example="agentflow_core/migrations/versions/0455_question_set_create_keys.py:28",
        rationale=(
            "A silent no-op downgrade reports success while leaving the schema at the newer revision. There is no "
            "case to waive: an irreversible revision says so with IrreversibleMigration. " + _HISTORY
        ),
    ),
    Rule(
        id=ONLINE_INDEX,
        title="index on an existing table built without CONCURRENTLY",
        detector=Visitor(_per_file(online_index)),
        scope=SCOPE,
        fixtures="mig_lint_online_index",
        waiver_cases={
            "empty-table": (
                "the table was created by an earlier revision of the same unreleased change and holds no rows yet, "
                "so a plain build cannot block writers (the detector only sees tables created in this revision)"
            ),
        },
        fix=(
            "Build indexes on existing tables online: "
            "`online_index_v1.create_index_concurrently(name, 'CREATE INDEX CONCURRENTLY ...')`."
        ),
        example="agentflow_core/migrations/online_index_v1.py:28",
        rationale=(
            "A plain CREATE INDEX holds a SHARE lock that blocks every write to the table for the whole build. "
            + _HISTORY
        ),
    ),
    Rule(
        id=TIMEOUT,
        title="lock_timeout/statement_timeout set inside a revision",
        detector=Visitor(_per_file(timeout)),
        scope=SCOPE,
        fixtures="mig_lint_timeout",
        fix=(
            "Remove the SET; migrations/env.py applies the operator's lock and statement timeouts. Online index "
            "builds get their lock budget from agentflow_core.migrations.online_index_v1."
        ),
        example="agentflow_core/migrations/env.py",
        rationale=(
            "The operator owns the lock and statement budget for a deploy; a revision that sets its own overrides "
            "it for every tenant. No case to waive. " + _HISTORY
        ),
    ),
    Rule(
        id=IMPORTS,
        title="revision or migration helper imports live application code",
        detector=Visitor(_per_file(imports)),
        scope=IMPORTS_SCOPE,
        fixtures="mig_lint_imports",
        fix=(
            "Copy the logic into a versioned, frozen migrations/<name>_v1.py module instead of importing live "
            "agentflow_core/app/config/tools code. A helper revisions already import is "
            "hash-locked: freeze it in a new "
            "_v2 module, or change it under the migration-history-change label with an upgrade proof."
        ),
        example="agentflow_core/migrations/frozen_0366_kb_vectors_v1.py",
        rationale=(
            "A revision must replay identically forever; importing live code changes what an old revision does "
            "whenever that code changes. The same holds for every helper under migrations/ that revisions import, "
            "at any revision number (the Alembic runner modules env.py, connection_envelope.py and "
            "schema_contract.py are out of scope: no revision imports them). No case to waive. " + _HISTORY
        ),
    ),
    Rule(
        id=HOT_TABLE,
        title="single-statement rewrite of a hot table",
        detector=Visitor(_hot_table_check),
        scope=SCOPE,
        fixtures="mig_lint_hot_table",
        waiver_cases={
            "bounded-rows": (
                "the WHERE clause selects a fixed, known-small set of rows (a handful of keys, or rows this release "
                "just inserted), so the statement cannot hold the DDL transaction's locks for long"
            ),
        },
        fix=(
            "Pass the statement to `backfill_v1.run_batched(name, statement, start_after=...)` "
            "(migrations/backfill_v1.py: keyset batches committed one by one, resumable), in its own revision after "
            "the DDL."
        ),
        example="rules/fixtures/mig_lint_hot_table/good/run_batched.py",
        rationale=(
            f"{', '.join(HOT_TABLES)} grow without bound per tenant; one UPDATE/DELETE over them inside the DDL "
            "transaction locks every row it touches until the whole deploy commits. " + _HISTORY
        ),
    ),
    Rule(
        id=RETIRED_HELPER,
        title="revision imports a frozen helper retired before it",
        detector=Script(retired_helper_findings),
        scope=SCOPE,
        waivers="none",
        fix=(
            "Import the successor the message names (agentflow_core.migrations.model_retirement -> use "
            "agentflow_core.migrations.model_retirement_v2). A frozen helper is hash-locked, so it is never edited "
            "to fit the newer schema."
        ),
        example="agentflow_core/migrations/model_retirement_v2.py",
        rationale=(
            "A frozen helper is replayed byte for byte by the revisions that already import it, so it keeps reading "
            "the schema of its time. A later revision that changes that schema (0480 replaced "
            "llm_configurations.deleted_at with archived_at) leaves the helper failing on any revision after it, and "
            "only a run against a migrated database would notice. The chain, not the file number, decides what comes "
            "after. No case to waive."
        ),
    ),
]
