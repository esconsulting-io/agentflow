"""The core new-agent template: what a new agent receives for each resource type it can carry.

``GET /agents/new-agent-template`` returns it, ``POST /agents`` applies it to every per-type list the request
omits, and each catalog's ``default_for_new_agent`` reports membership in it. Each type's default rule lives in
one function (the tool rule is ``framework.tools.catalog.is_default_for_new_agent``); the catalogs call that
function instead of restating the rule.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import MAIN_AGENT_NAME
from framework.artifacts.defaults import load_artifact_defaults
from framework.database.migration_models import Agent as AgentModel, ArtifactModel, SkillModel, ToolModel
from framework.extensions.catalog_exposure import is_artifact_exposed_in_catalog, is_tool_exposed_in_catalog
from framework.guardrails.definitions import load_guardrail_definitions
from framework.mentions.catalog import list_mention_types
from framework.models.enums import ExecutionType
from framework.prompts.catalog import PromptBlockCatalogItem, default_prompt_block_ids
from framework.prompts.catalog_projection import load_agent_prompt_block_catalog
from framework.skills.defaults import load_skill_defaults
from framework.tools.catalog import is_default_for_new_agent
from framework.utils.db_session import session_scope

# Placeholder identity for a not-yet-created agent's prompt catalog. It never collides with a code agent name, so
# configurable dynamic blocks that target user-created agents resolve to it and no ``agents=[...]``-scoped block does.
PROSPECTIVE_AGENT_NAME = "__prospective_agent__"

# New agents start with no knowledge bases; each is assigned deliberately.
NEW_AGENT_DEFAULT_KNOWLEDGE_BASE_IDS: frozenset[str] = frozenset()

# Artifact types a new agent receives, in creation-UI order. ``automation`` and ``draft_slack_message`` are
# extension types; a type that is not registered in this installation is not part of the template.
NEW_AGENT_DEFAULT_ARTIFACT_TYPES: tuple[str, ...] = (
    "automation",
    "draft_slack_message",
    "html_canvas",
    "report",
    "spreadsheet",
)


# Skills a new agent receives, in creation-UI order. Canvas, podcast, planning, report and goal skills reach an agent
# through the tools, artifacts and runs that need them, so they are not listed. ``customer-communications-playbook`` and
# ``email-drafting`` are extension skills; a skill that is not discovered in this installation is not part of the
# template.
NEW_AGENT_DEFAULT_SKILL_NAMES: tuple[str, ...] = (
    "brand",
    "rich-ui",
    "customer-communications-playbook",
    "email-drafting",
)


@dataclass(frozen=True, slots=True)
class NewAgentTemplate:
    """Resource ids a new agent receives, per type. Every id is assignable at read time."""

    tool_ids: list[str]
    skill_ids: list[str]
    artifact_type_ids: list[str]
    knowledge_base_ids: list[str]
    guardrail_ids: list[str]
    prompt_block_ids: list[str]
    mention_type_ids: list[str]
    parent_ids: list[str]


def default_skill_ids_for_new_agents() -> list[str]:
    """The discovered new-agent skills' ids, in ``NEW_AGENT_DEFAULT_SKILL_NAMES`` order."""
    discovered = {default.name: default.id for default in load_skill_defaults()}
    return [discovered[name] for name in NEW_AGENT_DEFAULT_SKILL_NAMES if name in discovered]


def new_agent_default_skill_ids() -> frozenset[str]:
    return frozenset(default_skill_ids_for_new_agents())


def default_artifact_ids_for_new_agents() -> list[str]:
    """The registered new-agent artifact types' ids, in ``NEW_AGENT_DEFAULT_ARTIFACT_TYPES`` order."""
    registered = {default.name: default.id for default in load_artifact_defaults()}
    return [registered[name] for name in NEW_AGENT_DEFAULT_ARTIFACT_TYPES if name in registered]


def new_agent_default_artifact_type_ids() -> frozenset[str]:
    return frozenset(default_artifact_ids_for_new_agents())


def new_agent_default_guardrail_ids() -> frozenset[str]:
    return frozenset(definition.slug for definition in load_guardrail_definitions() if definition.assigned_by_default)


async def new_agent_prompt_catalog() -> list[PromptBlockCatalogItem]:
    """The Prompt Builder catalog a new agent starts from."""
    return await load_agent_prompt_block_catalog(
        PROSPECTIVE_AGENT_NAME, owner_agent_id=None, role=ExecutionType.SUB_AGENT.value
    )


async def build_new_agent_template(db: Any, *, session: AsyncSession | None = None) -> NewAgentTemplate:
    """Resolve the template against this tenant's catalogs, keeping only ids that are assignable now."""
    default_skill_ids = default_skill_ids_for_new_agents()
    default_artifact_ids = default_artifact_ids_for_new_agents()
    default_guardrail_ids = new_agent_default_guardrail_ids()
    async with session_scope(db, session) as scoped:
        tool_rows = (
            await scoped.execute(
                select(ToolModel.id, ToolModel.name).where(
                    ToolModel.available.is_(True), ToolModel.archived_at.is_(None)
                )
            )
        ).all()
        available_skill_ids = {
            str(skill_id)
            for skill_id in (
                await scoped.execute(
                    select(SkillModel.id).where(
                        SkillModel.id.in_(default_skill_ids),
                        SkillModel.is_active.is_(True),
                        SkillModel.available.is_(True),
                    )
                )
            ).scalars()
        }
        artifact_rows = (
            await scoped.execute(
                select(ArtifactModel.id, ArtifactModel.name).where(
                    ArtifactModel.id.in_(default_artifact_ids),
                    ArtifactModel.is_active.is_(True),
                    ArtifactModel.available.is_(True),
                )
            )
        ).all()
        guardrail_rows = await db.list_active_db_guardrails(session=scoped)
        main_agent_id = (
            await scoped.execute(
                select(AgentModel.id).where(AgentModel.name == MAIN_AGENT_NAME, AgentModel.is_active.is_(True))
            )
        ).scalar_one()
        mention_types = await list_mention_types(db, include_unavailable=False, session=scoped)
    available_artifact_ids = {str(row.id) for row in artifact_rows if is_artifact_exposed_in_catalog(row.name)}
    prompt_catalog = await new_agent_prompt_catalog()
    return NewAgentTemplate(
        tool_ids=sorted(
            str(row.id)
            for row in tool_rows
            if is_default_for_new_agent(row.name) and is_tool_exposed_in_catalog(row.name)
        ),
        skill_ids=[skill_id for skill_id in default_skill_ids if skill_id in available_skill_ids],
        artifact_type_ids=[
            artifact_id for artifact_id in default_artifact_ids if artifact_id in available_artifact_ids
        ],
        knowledge_base_ids=sorted(NEW_AGENT_DEFAULT_KNOWLEDGE_BASE_IDS),
        guardrail_ids=sorted(
            row["slug"] for row in guardrail_rows if row["slug"] in default_guardrail_ids and row["available"]
        ),
        prompt_block_ids=default_prompt_block_ids(prompt_catalog, agent_name=PROSPECTIVE_AGENT_NAME),
        mention_type_ids=[definition.id for definition in mention_types],
        parent_ids=[str(main_agent_id)],
    )
