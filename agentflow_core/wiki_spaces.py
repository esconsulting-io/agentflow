"""Which wiki a call addresses: one user's personal wiki in a scope partition, or the tenant's team wiki."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypeAlias

from agentflow_core.database.base import WikiOwnerKind, WikiScope
from agentflow_core.database.wiki_store import TEAM_WIKI_OWNER_ID
from agentflow_core.execution.runtime_partition import PersonalScopePartition


@dataclass(frozen=True, slots=True)
class TeamWiki:
    """The tenant's shared team wiki. It has no scope partition: every member and agent of the tenant sees it."""


TEAM_WIKI = TeamWiki()

WikiSpace: TypeAlias = PersonalScopePartition | TeamWiki
"""A personal partition (the caller's own wiki) or ``TEAM_WIKI``."""


@dataclass(frozen=True, slots=True)
class WikiStorageOwner:
    """The storage owner of a wiki call: ``(owner_kind, owner_user_id, scope_partition_key)`` in ``wiki_pages``."""

    owner_kind: WikiOwnerKind
    owner_user_id: str
    scope_partition_key: str | None


def wiki_space_scope(space: WikiSpace) -> WikiScope:
    if isinstance(space, TeamWiki):
        return "team"
    if isinstance(space, PersonalScopePartition):
        return "personal"
    raise TypeError(f"wiki space must be a PersonalScopePartition or TEAM_WIKI, got {type(space).__name__}")


def wiki_storage_owner(user_id: str, space: WikiSpace) -> WikiStorageOwner:
    """The rows a call reads and writes. ``user_id`` owns a personal wiki; it never owns team pages."""
    if wiki_space_scope(space) == "team":
        return WikiStorageOwner("tenant", TEAM_WIKI_OWNER_ID, None)
    assert isinstance(space, PersonalScopePartition)
    return WikiStorageOwner("user", user_id, space.scope_partition_key)


def wiki_space_binding_key(space: WikiSpace) -> str | None:
    """The value cursor bindings use for the space: the personal partition key, or a fixed team marker."""
    if wiki_space_scope(space) == "team":
        return "wiki:team:v1"
    assert isinstance(space, PersonalScopePartition)
    return space.scope_partition_key
