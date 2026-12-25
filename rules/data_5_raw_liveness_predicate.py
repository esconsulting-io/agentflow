"""DATA-5/raw-liveness-predicate: a query spells an entity's liveness from its paired flag columns.

Two query shapes are checked: an ORM attribute (``AgentTools.is_active``) and a raw SQL string (``FROM agent_tools
WHERE ... AND is_active``, ``a.is_active`` where ``a`` aliases ``agent_tools``) in ``text(...)`` or any other string.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
import re

from rules._ast import docstring_nodes
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

# Entity -> the lifecycle columns whose liveness is defined once, by the model's ``live()`` classmethod.
PAIRED_LIFECYCLE_COLUMNS: dict[str, frozenset[str]] = {
    "LLMConfigurationModel": frozenset({"archived_at", "is_active", "deleted_at"}),
    "CustomApiIntegrationModel": frozenset({"archived_at", "is_active", "deleted_at"}),
    "SlackInstallation": frozenset({"archived_at", "is_enabled", "disabled_at"}),
    "AgentMcpServer": frozenset({"archived_at", "is_active"}),
    "MentionTypeModel": frozenset({"archived_at", "is_active"}),
    "AgentSkills": frozenset({"archived_at", "is_active"}),
    "AgentArtifacts": frozenset({"archived_at", "is_active"}),
    "AgentTools": frozenset({"archived_at", "is_active"}),
    "AgentKnowledgeBases": frozenset({"archived_at", "is_active"}),
    "AgentGuardrails": frozenset({"archived_at", "is_active"}),
    "AgentSubagents": frozenset({"archived_at", "is_active"}),
    "GuardrailModel": frozenset({"archived_at", "is_active"}),
    "SkillModel": frozenset({"archived_at", "is_active"}),
    "SlackUserLink": frozenset({"archived_at", "is_active"}),
    "PromptBlock": frozenset({"archived_at", "is_active"}),
    "ArtifactModel": frozenset({"archived_at", "is_active"}),
    "KnowledgeBaseModel": frozenset({"archived_at", "is_active"}),
    "Conversation": frozenset({"archived_at", "is_active"}),
    "Agent": frozenset({"archived_at", "is_active"}),
}

# Entity -> its table, for raw SQL. tests/unit/rules/test_data_5_raw_liveness_predicate.py keeps it in step with
# each model's ``__tablename__``.
PAIRED_LIFECYCLE_TABLES: dict[str, str] = {
    "LLMConfigurationModel": "llm_configurations",
    "CustomApiIntegrationModel": "custom_api_integrations",
    "SlackInstallation": "slack_installations",
    "AgentMcpServer": "agent_mcp_servers",
    "MentionTypeModel": "mention_types",
    "AgentSkills": "agent_skills",
    "AgentArtifacts": "agent_artifacts",
    "AgentTools": "agent_tools",
    "AgentKnowledgeBases": "agent_knowledge_bases",
    "AgentGuardrails": "agent_guardrails",
    "AgentSubagents": "agent_subagents",
    "GuardrailModel": "guardrails",
    "SkillModel": "skills",
    "SlackUserLink": "slack_user_links",
    "PromptBlock": "prompt_blocks",
    "ArtifactModel": "artifacts",
    "KnowledgeBaseModel": "knowledge_bases",
    "Conversation": "conversations",
    "Agent": "agents",
}

# Table -> the legacy columns a raw query must not read (``archived_at`` is the one it should).
_LEGACY_SQL_COLUMNS: dict[str, frozenset[str]] = {
    table: PAIRED_LIFECYCLE_COLUMNS[model] - {"archived_at"} for model, table in PAIRED_LIFECYCLE_TABLES.items()
}
_ALL_LEGACY = frozenset().union(*_LEGACY_SQL_COLUMNS.values())

_LOOKS_LIKE_SQL = re.compile(r"\b(SELECT|UPDATE|INSERT|DELETE)\b", re.IGNORECASE)
_QUOTED = re.compile(r"'(?:[^']|'')*'")
_IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
_TOKEN = re.compile(
    rf"(?P<open>\()|(?P<close>\))"
    rf"|\b(?P<reset>SELECT|UNION|INTERSECT|EXCEPT)\b"
    rf"|\b(?P<conflict>ON\s+CONFLICT)\b"
    rf"|\b(?P<verb>FROM|JOIN|UPDATE|INTO)\s+(?:ONLY\s+)?(?P<table>{_IDENT})(?:\s+(?:AS\s+)?(?P<alias>{_IDENT}))?"
    rf"|(?P<as>\bAS\s+){_IDENT}"
    rf"|\b(?P<qual>{_IDENT})\.(?P<qcol>{_IDENT})\b"
    rf"|\b(?P<col>{_IDENT})\b",
    re.IGNORECASE,
)
# Words that can follow a table name but are not its alias.
_NOT_ALIAS = frozenset(
    {
        *("where", "on", "join", "left", "right", "inner", "outer", "full", "cross", "natural", "using", "set"),
        *("values", "select", "group", "order", "limit", "offset", "returning", "union", "intersect", "except"),
        *("for", "having", "window", "lateral", "default", "as"),
    }
)


def _sql_hits(sql: str) -> Iterator[tuple[int, str]]:
    """(offset, "table.column") for every legacy lifecycle column of a paired table the SQL reads or writes."""
    sql = _QUOTED.sub(lambda match: "'" + " " * (len(match.group()) - 2) + "'", sql)
    # Per parenthesis depth: alias (or table name) -> table, in the order the query names them; and the INSERT target.
    scopes: list[dict[str, str]] = [{}]
    targets: list[str] = [""]
    for match in _TOKEN.finditer(sql):
        if match["open"]:
            scopes.append({})
            targets.append("")
        elif match["close"]:
            if len(scopes) > 1:
                scopes.pop()
                targets.pop()
        elif match["reset"]:
            scopes[-1] = {}
        elif match["conflict"]:
            # ON CONFLICT ... DO UPDATE SET writes the INSERT target, whatever its SELECT read from.
            scopes[-1] = {targets[-1]: targets[-1]} if targets[-1] else {}
        elif match["table"]:
            table = match["table"].lower()
            if match["verb"].upper() == "INTO":
                targets[-1] = table
            scopes[-1][table] = table
            alias = (match["alias"] or "").lower()
            if alias and alias not in _NOT_ALIAS:
                scopes[-1][alias] = table
        elif match["qual"]:
            column = match["qcol"].lower()
            if column in _ALL_LEGACY:
                qualifier = match["qual"].lower()
                table = next((scope[qualifier] for scope in reversed(scopes) if qualifier in scope), "")
                if column in _LEGACY_SQL_COLUMNS.get(table, ()):
                    yield match.start("qcol"), f"{table}.{column}"
        elif match["col"]:
            column = match["col"].lower()
            if column in _ALL_LEGACY:
                # An unqualified column belongs to the innermost query that names tables.
                scope = next((scope for scope in reversed(scopes) if scope), {})
                for table in dict.fromkeys(scope.values()):
                    if column in _LEGACY_SQL_COLUMNS.get(table, ()):
                        yield match.start("col"), f"{table}.{column}"
                        break


def _string_parts(file: SourceFile) -> Iterator[tuple[int, str]]:
    """(first line, text) of every string literal and f-string outside docstrings; f-string holes become ``{}``."""
    skipped = docstring_nodes(file.tree)
    for joined in file.of(ast.JoinedStr):
        skipped.update(id(value) for value in joined.values)
        if id(joined) not in skipped:
            text = "".join(str(value.value) if isinstance(value, ast.Constant) else "{}" for value in joined.values)
            yield joined.lineno, text
    for node in file.of(ast.Constant):
        if isinstance(node.value, str) and id(node) not in skipped:
            yield node.lineno, node.value


def check(file: SourceFile):
    for node in file.of(ast.Attribute):
        value = node.value
        if isinstance(value, ast.Name) and node.attr in PAIRED_LIFECYCLE_COLUMNS.get(value.id, ()):
            yield node.lineno, f"{value.id}.{node.attr}"
    for lineno, text in _string_parts(file):
        if _LOOKS_LIKE_SQL.search(text):
            for offset, column in _sql_hits(text):
                yield lineno + text.count("\n", 0, offset), f"raw SQL reads {column}"


RULE = Rule(
    id="DATA-5/raw-liveness-predicate",
    title="liveness spelled from a paired lifecycle flag instead of the model's live()",
    detector=Visitor(check),
    scope=PRODUCTION.but(exclude=["agentflow_core/database/migration_models.py"]),
    fix=(
        "Filter with `<Model>.live()`, or `archived_at IS NULL` in raw SQL; `archived_at` is the one lifecycle "
        "column (the legacy flag and timestamp are derived from it by a trigger until they are dropped)."
    ),
    example="agentflow_core/tools/custom_api_service.py:170",
    rationale=(
        "Two columns spell one state; readers that test one of them, or both differently, disagree about which rows "
        "are live (CQ-093)."
    ),
)
