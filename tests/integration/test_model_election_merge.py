"""A tenant that used ``model_election`` keeps working once the vote is a ``model_council`` judgment.

Real PostgreSQL tenant at the schema head. The tenant is bootstrapped, then given what a pre-merge tenant holds: the
``model_election`` tool and artifact catalog rows, agent assignments and grants on them, and a conversation with a
finished election (its call, result, presentation markers and artifact row). Migration 0372 then runs on that
database and the tenant boots again, as a deploy does.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
import importlib
import json
from typing import Any
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.tool_executor import ToolExecutor
from agentflow_core.artifacts import compute_artifact_preview
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.history_rebuilder import rebuild
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_database
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.tools.registry import tool_registry
from agentflow_core.utils.async_tasks import drain_background_tasks
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.tenant_model_policy import use_platform_provider_keys

pytestmark = [pytest.mark.integration, pytest.mark.database]

_OWNER = canonical_test_user_id("auth0|election-owner")
_ARTIFACT_ID = "art_election0001"
_TRUE_FALSE_ARTIFACT_ID = "art_election0002"
_CALL_ID = "call_stored_election"
_STORED_ARGUMENTS = {
    "question": "Which rollout paths should we fund?",
    "ballot_type": "multi_choice",
    "options": ["Ship", "Wait", "Pilot"],
    "rounds": 1,
}
_VOTES = [
    {"speaker": "Socrates", "model": "openai/gpt-5.5", "vote": ["Ship", "Pilot"], "status": "cast"},
    {"speaker": "Hypatia", "model": "anthropic/claude-opus-4-6", "vote": ["Pilot"], "status": "cast"},
    {
        "speaker": "Euclid",
        "model": "xai/grok-4",
        "vote": None,
        "status": "abstained",
        "error": "provider outage",
    },
]
_TALLY = {
    "total_ballots": 3,
    "cast_ballots": 2,
    "abstentions": 1,
    "options": [{"option": "Ship", "votes": 1}, {"option": "Wait", "votes": 0}, {"option": "Pilot", "votes": 2}],
    "winners": ["Pilot"],
    "tie": False,
}
_ANSWER = "Model Election result: Pilot. Tally: Ship: 1, Wait: 0, Pilot: 2"
# The content the ``model_election`` tool stored for a finished multi-choice election.
_ELECTION_CONTENT = {
    "question": _STORED_ARGUMENTS["question"],
    "ballot_type": "multi_choice",
    "options": _STORED_ARGUMENTS["options"],
    "rounds": 1,
    "max_turns": 10,
    "orchestration_mode": "round_robin",
    "deliberation_style": "balanced",
    "phase": "complete",
    "status_label": "The abacus has spoken.",
    "cast": [
        {"name": vote["speaker"], "pov": "a view", "deliberation_style": "balanced", "model": vote["model"]}
        for vote in _VOTES
    ],
    "turns": [
        {
            "round": 1,
            "speaker": vote["speaker"],
            "pov": "a view",
            "deliberation_style": "balanced",
            "model": vote["model"],
            "argument": f"{vote['speaker']} argues.",
            "failed": False,
            "streaming": False,
        }
        for vote in _VOTES
    ],
    "votes": _VOTES,
    "tally": _TALLY,
    "answer": _ANSWER,
}
# The content the tool stored for a ``true_false`` election, whose options it always set to True / False.
_TRUE_FALSE_CONTENT = {
    **_ELECTION_CONTENT,
    "question": "Should we ship?",
    "ballot_type": "true_false",
    "options": ["True", "False"],
    "votes": [
        {"speaker": "Socrates", "model": "openai/gpt-5.5", "vote": "True", "status": "cast"},
        {"speaker": "Hypatia", "model": "anthropic/claude-opus-4-6", "vote": "False", "status": "cast"},
        {"speaker": "Euclid", "model": "xai/grok-4", "vote": "True", "status": "cast"},
    ],
    "tally": {
        "total_ballots": 3,
        "cast_ballots": 3,
        "abstentions": 0,
        "options": [{"option": "True", "votes": 2}, {"option": "False", "votes": 1}],
        "winners": ["True"],
        "tie": False,
    },
    "answer": "Model Election result: True. Tally: True: 2, False: 1",
}
_STORED_RESULT = {
    "type": "model_election_result",
    "artifact_ids": [_ARTIFACT_ID],
    "answer": _ANSWER,
    "ballot_type": "multi_choice",
    "options": _STORED_ARGUMENTS["options"],
    "votes": _VOTES,
    "tally": _TALLY,
}


@dataclass(frozen=True)
class _World:
    tenant: str
    conversation_id: str
    # Agent ids: ``main`` holds both tools as system defaults, ``enabled`` holds only a user-enabled election,
    # ``disabled`` holds a user-enabled election and a user-disabled council.
    main: str
    enabled: str
    disabled: str


def _seed_then_migrate(
    connection: sa.Connection, election_world: _World, council_rows: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Give the bootstrapped tenant its pre-merge election rows, then run migration 0372 on the same connection.

    ``council_rows`` is the state of the tenant's ``model_council`` tool and artifact catalog rows when the
    migration runs: ``present``, ``inactive`` (tool archived, artifact deactivated) or ``missing``.
    """
    council_tool_id = connection.execute(sa.text("SELECT id FROM tools WHERE name = 'model_council'")).scalar_one()
    election_tool_id = uuid.uuid4()
    connection.execute(
        sa.text(
            "INSERT INTO tools (id, name, description, configuration, source, available, is_public) "
            "SELECT :id, 'model_election', description, configuration, 'system', true, true "
            "FROM tools WHERE name = 'model_council'"
        ),
        {"id": election_tool_id},
    )
    council_artifact_id = connection.execute(
        sa.text("SELECT id FROM artifacts WHERE name = 'model_council' AND is_active")
    ).scalar_one()
    election_artifact_id = uuid.uuid4()
    copied = [
        column["name"]
        for column in sa.inspect(connection).get_columns("artifacts")
        if column["name"] not in {"id", "name", "label"}
    ]
    connection.execute(
        sa.text(
            f"INSERT INTO artifacts (id, name, label, {', '.join(copied)}) "
            f"SELECT :id, 'model_election', 'Model Election', {', '.join(copied)} "
            "FROM artifacts WHERE id = :council_id"
        ),
        {"id": election_artifact_id, "council_id": council_artifact_id},
    )

    def assign(agent_id: str, tool_id: uuid.UUID, source: str, *, active: bool = True, config: dict | None = None):
        connection.execute(
            sa.text(
                "INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source) "
                "VALUES (:agent_id, :tool_id, CAST(:config AS jsonb), :active, :source)"
            ),
            {
                "agent_id": agent_id,
                "tool_id": tool_id,
                "config": json.dumps(config or {}),
                "active": active,
                "source": source,
            },
        )

    connection.execute(
        sa.text("DELETE FROM agent_tools WHERE tool_id = :tool_id AND agent_id IN (:enabled, :disabled)"),
        {"tool_id": council_tool_id, "enabled": election_world.enabled, "disabled": election_world.disabled},
    )
    assign(election_world.main, election_tool_id, "system_default")
    assign(election_world.enabled, election_tool_id, "user", config={"require_approval": True})
    assign(election_world.disabled, election_tool_id, "user")
    assign(election_world.disabled, council_tool_id, "user", active=False)
    connection.execute(
        sa.text("DELETE FROM agent_artifacts WHERE artifact_id = :artifact_id AND agent_id IN (:enabled, :disabled)"),
        {"artifact_id": council_artifact_id, "enabled": election_world.enabled, "disabled": election_world.disabled},
    )
    for agent_id, source in ((election_world.main, "system_default"), (election_world.enabled, "user")):
        connection.execute(
            sa.text(
                "INSERT INTO agent_artifacts (agent_id, artifact_id, is_active, assignment_source) "
                "VALUES (:agent_id, :artifact_id, true, :source)"
            ),
            {"agent_id": agent_id, "artifact_id": election_artifact_id, "source": source},
        )
    for artifact_id, content in ((_ARTIFACT_ID, _ELECTION_CONTENT), (_TRUE_FALSE_ARTIFACT_ID, _TRUE_FALSE_CONTENT)):
        connection.execute(
            sa.text(
                "INSERT INTO artifact_instances "
                "(id, conversation_id, artifact_type, content, state, created_by_part_id) "
                "VALUES (:id, :conversation_id, 'model_election', CAST(:content AS jsonb), "
                '\'{"stream_status": "complete"}\'::jsonb, :part_id)'
            ),
            {
                "id": artifact_id,
                "conversation_id": election_world.conversation_id,
                "content": json.dumps(content),
                "part_id": f"{election_world.conversation_id}-user",
            },
        )
    if council_rows == "inactive":
        connection.execute(sa.text("UPDATE tools SET archived_at = CURRENT_TIMESTAMP WHERE name = 'model_council'"))
        connection.execute(
            sa.text("UPDATE artifacts SET is_active = false WHERE id = :id"), {"id": council_artifact_id}
        )
    elif council_rows == "missing":
        connection.execute(sa.text("DELETE FROM tools WHERE name = 'model_council'"))
        connection.execute(sa.text("DELETE FROM artifacts WHERE id = :id"), {"id": council_artifact_id})

    migration = importlib.import_module("agentflow_core.migrations.versions.0372_merge_model_election_into_council")
    monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
    migration.upgrade()


@pytest_asyncio.fixture
async def election_world(_legacy_lifecycle_database, request, processing_tenant, monkeypatch) -> AsyncIterator[_World]:
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
    db = await get_database()
    await bootstrap_tenant(db)
    async with db.async_session_factory() as session:
        agents = dict(
            (await session.execute(sa.text("SELECT name, id FROM agents WHERE is_active ORDER BY name"))).all()
        )
    main = agents.pop("MainAgent")
    enabled = agents.pop("ResearchAgent")
    disabled = next(iter(agents.values()))
    conversation = await ConversationService.create_conversation(
        title="stored election", owner_user_id=_OWNER, agent_id=main
    )
    stored = _World(processing_tenant, conversation.id, main, enabled, disabled)
    part = {"conversation_id": conversation.id, "status": "completed"}
    call = {"call_id": _CALL_ID, "parent_call_id": "stored_root", "root_call_id": "stored_root"}
    await insert_historical_conversation_parts(
        ConversationPartData(id=f"{conversation.id}-user", part_type="user", content="Run the vote", seq=1, **part),
        ConversationPartData(
            id=f"{conversation.id}-request",
            part_type="tool_request",
            tool_name="model_election",
            input_data=_STORED_ARGUMENTS,
            seq=2,
            **part,
            **call,
        ),
        ConversationPartData(
            id=f"{conversation.id}-response",
            part_type="tool_response",
            tool_name="model_election",
            output_data=_STORED_RESULT,
            seq=3,
            **part,
            **call,
        ),
        ConversationPartData(
            id=f"{conversation.id}-text",
            part_type="agent_text",
            content=(
                f'Pilot wins. <artifact-marker type="model_election" id="{_ARTIFACT_ID}" stream_status="complete" '
                f'has_renderable_payload="true" /> Earlier: [artifact:model_election:{_ARTIFACT_ID}]'
            ),
            call_id="stored_root",
            root_call_id="stored_root",
            seq=4,
            **part,
        ),
        # The shape migration 0091 left on a tool response it renamed from ``model_ballot``.
        ConversationPartData(
            id=f"{conversation.id}-legacy-response",
            part_type="tool_response",
            tool_name="model_election",
            output_data={"artifact_type": "model_election", "id": _ARTIFACT_ID},
            call_id="call_legacy_election",
            parent_call_id="stored_root",
            root_call_id="stored_root",
            seq=5,
            **part,
        ),
    )
    async with db.engine.begin() as connection:
        await connection.run_sync(_seed_then_migrate, stored, getattr(request, "param", "present"), monkeypatch)
    await bootstrap_tenant(db)
    set_full_context_fixture(None, processing_tenant, _OWNER, agent_id=main)
    try:
        yield stored
    finally:
        clear_context()
        await drain_background_tasks(timeout=10)


async def _rows(statement: str) -> list[Any]:
    async with (await get_database()).async_session_factory() as session:
        return list((await session.execute(sa.text(statement))).all())


async def test_a_stored_election_reads_as_a_council_vote_and_its_assignments_move_to_the_council(
    election_world: _World,
) -> None:
    """Fails when a stored election artifact no longer reads or summarizes as a council vote, when a true/false
    election keeps a ballot type the council does not have or loses its options, votes or tally, keeps a marker of
    the removed type, loses a member's vote or the tally, when an agent's election assignment or grant is not
    carried to the council with its source, state and config, when an explicit council decision is overwritten,
    or when the next boot leaves the election tool active or assignable."""
    artifacts = {
        artifact.id: artifact
        for artifact in await ArtifactService.get_artifacts_by_conversation(election_world.conversation_id)
    }
    assert {artifact.artifact_type for artifact in artifacts.values()} == {"model_council"}
    artifact = artifacts[_ARTIFACT_ID]
    assert artifact.content == {**_ELECTION_CONTENT, "judgment_type": ["vote"]}
    assert artifacts[_TRUE_FALSE_ARTIFACT_ID].content == {
        **_TRUE_FALSE_CONTENT,
        "judgment_type": ["vote"],
        "ballot_type": "single_choice",
    }
    preview = compute_artifact_preview("model_council", artifact.content)
    assert {key: preview[key] for key in ("subtitle", "ballot_type", "vote_count", "tally", "preview")} == {
        "subtitle": "Winner: Pilot",
        "ballot_type": "multi_choice",
        "vote_count": 3,
        "tally": _TALLY,
        "preview": _ANSWER,
    }

    parts = {
        part.id.removeprefix(f"{election_world.conversation_id}-"): part
        for part in await ConversationService.get_conversation_parts(election_world.conversation_id, limit=None)
    }
    assert parts["text"].content == (
        f'Pilot wins. <artifact-marker type="model_council" id="{_ARTIFACT_ID}" stream_status="complete" '
        f'has_renderable_payload="true" /> Earlier: [artifact:model_council:{_ARTIFACT_ID}]'
    )
    assert parts["legacy-response"].output_data == {"artifact_type": "model_council", "id": _ARTIFACT_ID}
    assert (parts["request"].tool_name, parts["request"].input_data) == ("model_election", _STORED_ARGUMENTS)
    assert (parts["response"].tool_name, parts["response"].output_data) == ("model_election", _STORED_RESULT)

    tool_assignments = {
        (row.agent_id, row.name): (row.assignment_source, row.is_active, row.config)
        for row in await _rows(
            "SELECT a.agent_id, t.name, a.assignment_source, a.is_active, a.config FROM agent_tools a "
            "JOIN tools t ON t.id = a.tool_id WHERE t.name IN ('model_council', 'model_election')"
        )
    }
    assert tool_assignments == {
        (election_world.main, "model_council"): ("system_default", True, {"_required_by": ["Artifact: model_council"]}),
        (election_world.enabled, "model_council"): (
            "user",
            True,
            {"require_approval": True, "_required_by": ["Artifact: model_council"]},
        ),
        (election_world.disabled, "model_council"): ("user", False, {}),
    }
    artifact_grants = {
        (row.agent_id, row.name): (row.assignment_source, row.is_active)
        for row in await _rows(
            "SELECT g.agent_id, r.name, g.assignment_source, g.is_active FROM agent_artifacts g "
            "JOIN artifacts r ON r.id = g.artifact_id WHERE r.name IN ('model_council', 'model_election')"
        )
    }
    assert artifact_grants == {
        (election_world.main, "model_council"): ("system_default", True),
        (election_world.enabled, "model_council"): ("user", True),
    }
    assert await _rows("SELECT name FROM artifacts WHERE name = 'model_election' AND is_active") == []
    ((archived,),) = await _rows("SELECT archived_at IS NOT NULL FROM tools WHERE name = 'model_election'")
    assert archived is True

    offered = {}
    for agent_id in (election_world.main, election_world.enabled, election_world.disabled):
        agent = await AgentFactory.create_from_db(agent_id)
        names = {definition["function"]["name"] for definition in agent.tool_manager.get_openai_tools()}
        offered[agent_id] = sorted(names & {"model_council", "model_election"})
    assert offered == {
        election_world.main: ["model_council"],
        election_world.enabled: ["model_council"],
        election_world.disabled: [],
    }


@pytest.mark.parametrize("election_world", ["inactive", "missing"], indirect=True)
async def test_no_election_assignment_is_lost_when_the_council_rows_are_inactive_or_missing(
    request, election_world: _World
) -> None:
    """Fails when the migration deletes an agent's election tool assignment or artifact grant without that agent
    holding the council counterpart, or when an assignment carried onto an archived, deactivated or seeded council
    row is not active on the row the next boot restores."""
    council_rows = request.node.callspec.params["election_world"]
    tools = {
        row.name: (row.assignment_source, row.is_active, row.config["require_approval"])
        for row in await _rows(
            "SELECT t.name, a.assignment_source, a.is_active, a.config FROM agent_tools a "
            f"JOIN tools t ON t.id = a.tool_id WHERE a.agent_id = '{election_world.enabled}' "
            "AND t.name IN ('model_council', 'model_election')"
        )
    }
    assert tools == {"model_council": ("user", True, True)}
    ((archived, source),) = await _rows(
        "SELECT archived_at IS NOT NULL, source FROM tools WHERE name = 'model_council'"
    )
    assert (archived, source) == (False, "system")

    grants = {
        row.name: (row.assignment_source, row.is_active, row.catalog_active)
        for row in await _rows(
            "SELECT r.name, g.assignment_source, g.is_active, r.is_active AS catalog_active FROM agent_artifacts g "
            f"JOIN artifacts r ON r.id = g.artifact_id WHERE g.agent_id = '{election_world.enabled}' "
            "AND r.name IN ('model_council', 'model_election')"
        )
    }
    # With no council artifact row to receive it, the grant stays on the deactivated election row.
    assert grants == (
        {"model_council": ("user", True, True)}
        if council_rows == "inactive"
        else {"model_election": ("user", True, False)}
    )

    agent = await AgentFactory.create_from_db(election_world.enabled)
    names = {definition["function"]["name"] for definition in agent.tool_manager.get_openai_tools()}
    assert names & {"model_council", "model_election"} == {"model_council"}


async def test_a_stored_election_call_replays_as_it_ran_and_a_reissued_one_names_the_council_vote(
    election_world: _World,
) -> None:
    """Fails when a conversation holding a ``model_election`` call no longer rebuilds into history with the call
    and result it stored, or when the model reissuing that call runs something or is not told the replacement."""
    history = await rebuild(election_world.conversation_id)

    replayed = {call["id"]: call for message in history for call in message.get("tool_calls") or []}[_CALL_ID]
    assert (replayed["function"]["name"], json.loads(replayed["function"]["arguments"])) == (
        "model_election",
        _STORED_ARGUMENTS,
    )
    (stored_result,) = [m for m in history if m.get("role") == "tool" and m.get("tool_call_id") == _CALL_ID]
    assert json.loads(stored_result["content"]) == _STORED_RESULT

    agent = await AgentFactory.create_from_db(election_world.main)
    assert tool_registry.get_tool("model_election") is None
    executor = ToolExecutor(
        tool_manager=agent.tool_manager,
        memory_manager=agent.memory_manager,
        agent_name=agent.name,
        agent_id=election_world.main,
        allowed_tool_names=agent._tool_names_from_definitions(agent.tool_manager.list_tools()),
    )
    context = ExecutionContext(call_id="root-call", root_call_id="root-call")
    reissued = {"id": "call_reissued", "type": "function", "function": replayed["function"]}
    [event async for event in executor.execute(tool_calls=[reissued], context=context)]

    (answer,) = [json.loads(m["content"]) for m in context.conversation_history if m.get("role") == "tool"]
    assert (answer["error_type"], answer["retryable"], answer["error_message"]) == (
        "TOOL_RETIRED",
        False,
        "model_election was retired. Use model_council(question, judgment_type=['vote'], options=[...]) for a "
        "tallied vote; add ballot_type='multi_choice' to let each member select several options, and pass "
        "options=['True', 'False'] for a true/false ballot.",
    )
    assert len(await ArtifactService.get_artifacts_by_conversation(election_world.conversation_id)) == 2
    assert tool_registry.is_evictable("model_election") is False
