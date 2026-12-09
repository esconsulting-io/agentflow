"""DATA-5/raw-liveness-predicate: a query spells an entity's liveness from its paired flag columns."""

from __future__ import annotations

import ast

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
}


def check(file: SourceFile):
    for node in file.of(ast.Attribute):
        value = node.value
        if isinstance(value, ast.Name) and node.attr in PAIRED_LIFECYCLE_COLUMNS.get(value.id, ()):
            yield node.lineno, f"{value.id}.{node.attr}"


RULE = Rule(
    id="DATA-5/raw-liveness-predicate",
    title="liveness spelled from a paired lifecycle flag instead of the model's live()",
    detector=Visitor(check),
    scope=PRODUCTION.but(exclude=["framework/database/migration_models.py"]),
    fix=(
        "Filter with `<Model>.live()`; `archived_at` is the one lifecycle column (the legacy flag and timestamp are "
        "derived from it by a trigger until they are dropped)."
    ),
    example="framework/integrations/custom_api_service.py:170",
    rationale=(
        "Two columns spell one state; readers that test one of them, or both differently, disagree about which rows "
        "are live (CQ-093)."
    ),
)
