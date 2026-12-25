"""The assignments one evaluated agent runs with instead of its saved ones.

While a proposed setup is bound, every assignment read built with ``assignment_text`` sees that agent's proposed rows
in place of its saved rows, so building the agent, rechecking its authority and listing its resources answer as if the
setup were saved: a sub-agent that inherits the agent's tools inherits the proposed ones, as it would after a save.
Rows of every other agent, and reads outside the scope or under ``proposed_setup_scope(None)``, are the saved ones.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cached_property, wraps
import json
import re
from typing import Any, Protocol

from pydantic import JsonValue
from sqlalchemy import TextClause, text

from agentflow_core.utils.json_types import JsonObject

# Each assignment table and the column that names its resource.
ASSIGNMENT_COLUMNS = {
    "agent_tools": "tool_id",
    "agent_skills": "skill_id",
    "agent_artifacts": "artifact_id",
    "agent_knowledge_bases": "knowledge_base_id",
    "agent_guardrails": "guardrail_id",
}


# Protocols, because the models and skills that define these sit in tiers above the database.
class UnsavedSkill(Protocol):
    """The parts of an unsaved skill definition its readers use."""

    @property
    def name(self) -> str: ...
    @property
    def description(self) -> str: ...
    @property
    def body(self) -> str: ...
    @property
    def tags(self) -> Sequence[str]: ...
    @property
    def required_tools(self) -> Sequence[str]: ...
    @property
    def required_artifacts(self) -> Sequence[str]: ...
    @property
    def required_skills(self) -> Sequence[str]: ...
    @property
    def files(self) -> Mapping[str, str]: ...
    @property
    def frontmatter(self) -> dict[str, JsonValue]: ...


class ProposedSetup(Protocol):
    """The parts of ``framework.models.proposed_setup.ProposedSetup`` its readers use."""

    @property
    def agent_id(self) -> str: ...
    @property
    def changes(self) -> Mapping[str, Any]: ...
    @cached_property
    def skills(self) -> Mapping[str, UnsavedSkill]: ...
    @property
    def prompt_block_ids(self) -> list[str]: ...
    @cached_property
    def sha256(self) -> str: ...
    def model_dump(self, *, mode: str) -> JsonObject: ...


_active_setup: ContextVar[ProposedSetup | None] = ContextVar("active_proposed_setup", default=None)


@contextmanager
def proposed_setup_scope(setup: ProposedSetup | None) -> Iterator[None]:
    """Run the block with ``setup`` bound; ``None`` runs every agent as saved, whatever the caller had bound."""
    token = _active_setup.set(setup)
    try:
        yield
    finally:
        _active_setup.reset(token)


def runs_evaluated_setup(chat: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Bind a chat to its evaluation's proposed setup, and every other chat to the agents as saved."""

    @wraps(chat)
    async def run(**kwargs: Any) -> Any:
        evaluation = kwargs.get("evaluation")
        with proposed_setup_scope(evaluation.proposed_setup if evaluation is not None else None):
            return await chat(**kwargs)

    return run


def active_proposed_setup(agent_id: str | None) -> ProposedSetup | None:
    """The setup this run proposes for ``agent_id``; ``None`` for every agent but the evaluated one."""
    setup = _active_setup.get()
    return setup if setup is not None and setup.agent_id == agent_id else None


def proposed_setup_payload(agent_id: str | None) -> JsonObject | None:
    """The setup a background tool job of ``agent_id`` must be rechecked and run under."""
    setup = active_proposed_setup(agent_id)
    return setup.model_dump(mode="json") if setup is not None else None


def proposed_setup_sha256() -> str | None:
    """Identity of the bound setup, for keys of content rendered from an agent's assignments."""
    setup = _active_setup.get()
    return setup.sha256 if setup is not None else None


def assignment_text(statement: str) -> TextClause:
    """``text(statement)`` for a SELECT over assignment tables, reading the bound setup's rows where one applies."""
    setup = _active_setup.get()
    if setup is None:
        return text(statement)
    parameters: dict[str, object] = {"setup_agent_id": setup.agent_id}
    overlays = []
    for table, column in ASSIGNMENT_COLUMNS.items():
        if table not in setup.changes or re.search(rf"\b{table}\b", statement) is None:
            continue
        # Inside its own definition the name still means the saved table; everywhere else it means this overlay.
        overlays.append(
            f"{table} AS NOT MATERIALIZED (SELECT * FROM {table} WHERE agent_id <> :setup_agent_id "  # noqa: S608  # QRY-5[fixed-identifier]: table/column come from ASSIGNMENT_COLUMNS
            f"OR {column}::text <> ALL(CAST(:{table}_replaced AS text[])) UNION ALL "
            f"SELECT * FROM jsonb_populate_recordset(NULL::{table}, CAST(:{table}_rows AS jsonb)))"
        )
        change = setup.changes[table]
        parameters[f"{table}_replaced"] = [*change.removed, *(row[column] for row in change.rows)]
        parameters[f"{table}_rows"] = json.dumps([{**row, "agent_id": setup.agent_id} for row in change.rows])
    if not overlays:
        return text(statement)
    body = f"SELECT * FROM ({statement}) overlaid" if statement.lstrip().startswith("WITH") else statement  # noqa: S608  # QRY-5[literal-fragment]: wraps the caller's own statement
    # allow[QRY-5/formatted-sql:fixed-identifier]: overlays name only ASSIGNMENT_COLUMNS tables; values bind
    return text(f"WITH {', '.join(overlays)} {body}").bindparams(**parameters)
