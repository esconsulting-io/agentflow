"""Who may read and change the tenant's team wiki, and how a change records its author.

| Actor | Read | Create, replace, edit, move | Delete |
| -- | -- | -- | -- |
| A person in the tenant (any human principal) | yes | yes | yes (the agent tool keeps its approval rule) |
| A run delegated by a person (its effective identity is that person) | yes | yes | yes, like the person |
| The tenant service principal (any non-human principal) | yes | only under the agent's write prefixes | no |

An agent reaches the team wiki only when an extension registered it with ``register_agent_team_wiki``; REST callers
need no registration, but only people may change team pages over REST.
"""

from __future__ import annotations

from agentflow_core.database.base import WikiAuthorData
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.installation.contributions import TeamWikiAgentContribution, extension_contribution_registry

__all__ = [
    "TeamWikiAgentContribution",
    "TeamWikiPermissionError",
    "is_person",
    "require_team_wiki_delete",
    "require_team_wiki_write",
    "team_wiki_agent_access",
    "wiki_author",
]


class TeamWikiPermissionError(PermissionError):
    """The principal may not make this change to the team wiki."""


def team_wiki_agent_access(agent_name: str | None) -> TeamWikiAgentContribution | None:
    """The agent's registered team wiki access, or ``None`` (also outside an agent run)."""
    if agent_name is None:
        return None
    return extension_contribution_registry.team_wiki_agent(agent_name)


def is_person(principal: AuthenticatedPrincipal) -> bool:
    """A human principal, including a run delegated by one (its effective identity is the person)."""
    return principal.principal_kind == "human"


def wiki_author(principal: AuthenticatedPrincipal, *, run_id: str | None) -> WikiAuthorData:
    """The author a change records: the person, or the non-human principal with the run that made it."""
    if is_person(principal):
        return WikiAuthorData(kind="user", id=principal.user_id)
    return WikiAuthorData(kind="service", id=principal.user_id, run_id=run_id)


def require_team_wiki_write(
    principal: AuthenticatedPrincipal, paths: tuple[str, ...], *, access: TeamWikiAgentContribution | None
) -> None:
    """Allow a person anywhere; allow another principal only under the agent's service write prefixes.

    ``access`` is the calling agent's registration; ``None`` (a REST call) admits people only. A move names both its
    source and destination paths.
    """
    if is_person(principal):
        return
    if access is None or not access.service_write_prefixes:
        raise TeamWikiPermissionError("Only people can change team wiki pages here.")
    outside = [path for path in paths if not access.service_may_write(path)]
    if outside:
        allowed = ", ".join(access.service_write_prefixes)
        raise TeamWikiPermissionError(
            f"The service principal may change team wiki pages only under {allowed}; {', '.join(outside)} is outside."
        )


def require_team_wiki_delete(principal: AuthenticatedPrincipal) -> None:
    """Only people (and runs delegated by them) delete team pages."""
    if not is_person(principal):
        raise TeamWikiPermissionError("Only people can delete team wiki pages.")
