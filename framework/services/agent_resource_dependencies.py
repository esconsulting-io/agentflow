"""Resolve exact resource selections from declarative catalog dependencies."""

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.artifacts.defaults import get_artifact_default
from framework.extensions.catalog_exposure import is_artifact_exposed_in_catalog, is_tool_exposed_in_catalog
from framework.knowledge.kb_capabilities import KB_CAPABILITY_TOOL_NAMES
from framework.skills.validation import validate_skill_required_tools


def resolve_selection(
    requirements: dict[str, set[str]],
    current: set[str],
    requested: set[str],
    *,
    preserve_orphans: set[str] | None = None,
    protected: set[str] | None = None,
) -> set[str]:
    """Cascade removals, keep shared requirements, then close explicit additions.

    Cycles are intentional capability bundles: an artifact, its producer, and
    its authoring skill are added or removed together.
    """
    # Catalog edits cannot remove extension-owned hidden assignments or their requirements.
    protected = set(protected or ())
    pending = list(protected)
    while pending:
        for dependency in requirements.get(pending.pop(), set()):
            if dependency not in protected:
                protected.add(dependency)
                pending.append(dependency)
    requested = requested | protected
    removed = current - requested
    while True:
        dependents = {key for key in current if requirements.get(key, set()) & removed}
        orphaned = {
            dependency
            for key in removed
            for dependency in requirements.get(key, set())
            if dependency in current
            and dependency not in (preserve_orphans or set())
            and not any(dependency in requirements.get(other, set()) for other in requested - removed)
        }
        expanded = removed | dependents | orphaned
        if expanded == removed:
            break
        removed = expanded

    selected = requested - removed
    missing = (selected - current) - requirements.keys()
    if missing:
        raise ValueError(f"Selected resources are missing or inactive: {', '.join(sorted(missing))}")
    pending = list(selected)
    while pending:
        key = pending.pop()
        for dependency in requirements.get(key, set()):
            if dependency in removed:
                raise ValueError(f"Selected resources require a resource being removed: {dependency}")
            if dependency not in requirements:
                raise ValueError(f"Required resource is missing or inactive: {dependency}")
            if dependency not in selected:
                selected.add(dependency)
                pending.append(dependency)
    return selected


@dataclass(frozen=True)
class AgentResourceSelection:
    tool_ids: list[str]
    kb_ids: list[str]
    skill_ids: list[str]
    artifact_ids: list[str]

    def keys(self) -> set[str]:
        return {
            f"{kind}:{resource_id}"
            for kind, ids in (
                ("tool", self.tool_ids),
                ("knowledge_base", self.kb_ids),
                ("skill", self.skill_ids),
                ("artifact", self.artifact_ids),
            )
            for resource_id in ids
        }


async def resolve_resource_selection_in_session(
    session: AsyncSession,
    *,
    requested: AgentResourceSelection,
    current: AgentResourceSelection | None = None,
    preserve_tool_ids: list[str] | None = None,
    materialize_kb_capabilities: bool = True,
) -> AgentResourceSelection:
    """Three set queries regardless of the selection's size or dependency depth."""
    tools = (await session.execute(text("SELECT id::text, name, is_active FROM tools"))).fetchall()
    skills = (
        await session.execute(text("SELECT id::text, name, required_tools, enabled FROM skills WHERE is_active = true"))
    ).fetchall()
    artifacts = (
        await session.execute(text("SELECT id::text, name, available FROM artifacts WHERE is_active = true"))
    ).fetchall()
    tool_keys = {row.name: f"tool:{row.id}" for row in tools}
    skill_keys = {row.name: f"skill:{row.id}" for row in skills}
    requirements: dict[str, set[str]] = {key: set() for key in tool_keys.values()}

    def tool_key(name: str) -> str:
        return tool_keys.get(name, f"tool:{name}")

    for skill in skills:
        requirements[skill_keys[skill.name]] = {
            tool_key(name) for name in ("load_skill", *validate_skill_required_tools(skill.required_tools))
        }
    for artifact in artifacts:
        key = f"artifact:{artifact.id}"
        requirements[key] = {tool_key("load_artifact_spec")}
        default = get_artifact_default(artifact.name)
        if default is None:
            continue
        # Producer tools and their playbooks are one capability, in both directions.
        companions = [tool_key(name) for name in default.required_tools]
        companions.extend(skill_keys.get(name, f"skill:{name}") for name in default.required_skills)
        requirements[key].update(companions)
        for companion in companions:
            if companion in requirements:
                requirements[companion].add(key)

    # Callers validate KB grants (availability and access); this graph owns their tool requirements.
    for kb_id in set(requested.kb_ids) | set(current.kb_ids if current else []):
        requirements[f"knowledge_base:{kb_id}"] = {tool_key(name) for name in KB_CAPABILITY_TOOL_NAMES}
    selected = resolve_selection(
        requirements,
        current.keys() if current else set(),
        requested.keys(),
        preserve_orphans={f"tool:{tool_id}" for tool_id in preserve_tool_ids or []},
        protected=(
            {
                *[f"tool:{row.id}" for row in tools if not is_tool_exposed_in_catalog(row.name)],
                *[f"artifact:{row.id}" for row in artifacts if not is_artifact_exposed_in_catalog(row.name)],
            }
            & current.keys()
            if current
            else set()
        ),
    )
    if not materialize_kb_capabilities:
        # KB convergence owns only tools not independently required by another resource.
        independent_requirements = {
            dependency
            for key in selected
            if not key.startswith("knowledge_base:")
            for dependency in requirements.get(key, set())
        }
        selected.difference_update(
            tool_key(name)
            for name in KB_CAPABILITY_TOOL_NAMES
            if tool_key(name).split(":", 1)[1] not in requested.tool_ids
            and tool_key(name) not in independent_requirements
        )
    unavailable = {
        *[tool_keys[row.name] for row in tools if not row.is_active],
        *[skill_keys[row.name] for row in skills if not row.enabled],
        *[f"artifact:{row.id}" for row in artifacts if not row.available],
    }
    newly_unavailable = (selected - (current.keys() if current else set())) & unavailable
    if newly_unavailable:
        raise ValueError(f"Required resources are unavailable: {', '.join(sorted(newly_unavailable))}")

    def ids(kind: str, proposed: list[str]) -> list[str]:
        selected_ids = {key.split(":", 1)[1] for key in selected if key.startswith(f"{kind}:")}
        return [
            *[resource_id for resource_id in dict.fromkeys(proposed) if resource_id in selected_ids],
            *sorted(selected_ids - set(proposed)),
        ]

    return AgentResourceSelection(
        tool_ids=ids("tool", requested.tool_ids),
        kb_ids=ids("knowledge_base", requested.kb_ids),
        skill_ids=ids("skill", requested.skill_ids),
        artifact_ids=ids("artifact", requested.artifact_ids),
    )
