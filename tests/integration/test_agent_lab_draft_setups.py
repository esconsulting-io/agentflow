"""Agent Lab drafts and evaluation candidates that add tools and guardrails: only their runs get them, and saving
one, as a fork or onto its source, stores exactly what ran.

PostgreSQL, the Lab lane worker, the evaluation worker, the chat runtime, the tools and guardrail enforcement are real.
Only the model provider and the guardrail model call are scripted.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest

from app import agent_lab_sessions
from app.api_errors import ApiError
from app.candidate_setup import resolve_candidate_setup
from app.endpoints import agent_lab, agent_lab_session_state
from framework.agents.configuration_service import AgentConfigurationService
from framework.conversations.system_events import SystemEventStore
from framework.database.connection import get_current_tenant, get_database
from framework.database.migration_models import ConversationRun
from framework.guardrails import catalog as guardrail_catalog, llm_evaluator
from framework.guardrails.catalog import create_guardrail
from framework.guardrails.catalog_store import GuardrailCatalogStore
from framework.guardrails.constants import PII_GUARDRAIL_ID
from framework.models.candidate_config_overrides import ResourceChange, ResourceChanges
from framework.services.agent_catalog_store import AgentCatalogStore
from framework.services.conversation_service import ConversationService
from tests.fixtures.guardrail_chat import GuardrailModel, block_verdict, root_answers
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.test_agent_lab_durable_dispatch import drain_lane_worker
from tests.integration.test_agent_lab_promotion_permissions import (  # noqa: F401  # lab_tenant is a fixture
    _client,
    _member_agent,
    lab_tenant,
)
from tests.integration.test_eval_improver_chat import private_tool
from tests.integration.test_evaluation_candidate_setup import (  # noqa: F401  # lab is a fixture
    _Lab,
    _outputs,
    _rows,
    _text,
    _tool_ids,
    lab,
)
from tests.integration.test_manager_wait_runtime import _function_call, _tool_names

pytestmark = [pytest.mark.integration, pytest.mark.database]

_REPLACEMENT = "This answer is outside the arithmetic policy."


async def _no_probe(**_kwargs: object) -> None:
    return None


async def _response_guardrail(monkeypatch: pytest.MonkeyPatch) -> str:
    """A workspace guardrail that replaces a violating answer; the agent does not have it."""
    monkeypatch.setattr(guardrail_catalog, "probe_guardrail_model", _no_probe)
    setting = await create_guardrail(
        name=f"Arithmetic answers {uuid4().hex[:6]}",
        description="",
        stage="response",
        execution_mode="blocking",
        policy="Never state the result of a calculation.",
        model=(await GuardrailCatalogStore(await get_database()).get_db_guardrail(PII_GUARDRAIL_ID))["model"],
        replacement_message=_REPLACEMENT,
        cadence="every_turn",
        check_every_n_messages=1,
        on_violation="replace",
        created_by="draft-setup-test",
    )
    return setting["id"]


async def _assignments(agent_id: str) -> list[Any]:
    """The agent's tool and guardrail rows as stored, archived ones included."""
    return await _rows(
        "SELECT 'tool', tool_id::text, archived_at IS NULL FROM agent_tools WHERE agent_id = :agent "
        "UNION ALL SELECT 'guardrail', guardrail_id::text, archived_at IS NULL FROM agent_guardrails "
        "WHERE agent_id = :agent ORDER BY 1, 2",
        agent=agent_id,
    )


async def _live(agent_id: str) -> tuple[set[str], set[str]]:
    """The agent's live tool ids and live guardrail slugs."""
    tools = await _rows(
        "SELECT tool_id::text FROM agent_tools WHERE agent_id = :agent AND archived_at IS NULL", agent=agent_id
    )
    guardrails = await _rows(
        "SELECT g.slug FROM agent_guardrails a JOIN guardrails g ON g.id = a.guardrail_id "
        "WHERE a.agent_id = :agent AND a.archived_at IS NULL",
        agent=agent_id,
    )
    return {tool for (tool,) in tools}, {slug for (slug,) in guardrails}


def _calculating(run: _Lab):
    """The agent calls the calculator when it has it, then answers with the result."""

    async def script(call: dict[str, Any]):
        if "calculator" not in _tool_names(call):
            return _text("Plain answer.")
        if not _outputs(call):
            return _function_call(0, "calculator", {"number1": 2, "number2": 2, "operator": "+"})
        return _text("Two plus two is four.")

    run.script = script


async def _approve_draft(agent_id: str, user: Any, resource_changes: dict[str, Any]) -> tuple[Any, Any, str]:
    """``user`` approves, in their own seeded Lab session of ``agent_id``, a recommendation making
    ``resource_changes``; the approved draft's lane is queued."""
    session = await agent_lab.create_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(candidate_ids=[agent_id], title="Draft setup"), user
    )
    summary_id = f"seed_{uuid4().hex}"
    observed = {
        "candidate_id": session.candidates[0].id,
        "message_id": f"original_{uuid4().hex}",
        "observed": True,
        "content": "The original answer",
    }
    await SystemEventStore.add_system_event_part(
        conversation_id=session.id,
        part_id=summary_id,
        content="What is two plus two?",
        extra_metadata={"agent_lab_event": "message", "message_id": summary_id, "responses": [observed]},
    )
    proposal = agent_lab_session_state.AgentLabProposal.model_validate(
        {
            "id": "proposal",
            "title": "Calculate",
            "hypothesis": "A calculator and an answer policy improve arithmetic answers.",
            "changes": [
                {"path": "resource_changes", "operation": "add", "value": resource_changes, "rationale": "Calculate"}
            ],
            "effective_config": {"resource_changes": resource_changes},
            "expected_tradeoffs": "One more tool call",
        }
    )
    parent = await ConversationService.get_conversation(session.id)
    await ConversationService.update_conversation(
        session.id,
        metadata={
            "agent_lab": {
                **parent.metadata["agent_lab"],
                "source_seed": {
                    "source_conversation_id": session.id,
                    "source_user_part_id": summary_id,
                    "source_assistant_part_id": observed["message_id"],
                    "source_agent_id": agent_id,
                },
                "auto": agent_lab.AgentLabAutoState(
                    proposals=[agent_lab.AgentLabStoredProposal(proposal=proposal)]
                ).model_dump(),
            }
        },
    )
    approved = await agent_lab.approve_agent_lab_recommendation(
        None, agent_lab.AgentLabProposalApprovalRequest(revision=0), session.id, "proposal", user
    )
    return approved, approved.candidates[1], summary_id


async def test_a_draft_lane_enforces_its_added_guardrail_on_that_lane_only(lab, monkeypatch) -> None:  # noqa: F811
    slug = await _response_guardrail(monkeypatch)
    (calculator,) = await _tool_ids("calculator")
    guardrail_model = GuardrailModel(block_verdict(slug))
    monkeypatch.setattr(llm_evaluator, "call_guardrail_model", guardrail_model)
    _calculating(lab)
    saved = await _assignments(lab.agent_id)

    _, draft, _ = await _approve_draft(
        lab.agent_id, lab.user, {"tools": {"add": [calculator]}, "guardrails": {"assign": [{"id": slug}]}}
    )
    await drain_lane_worker(get_current_tenant())

    # The lane ran the added tool, and the added guardrail replaced the answer it reviewed.
    assert guardrail_model.evaluated("Two plus two is four.")
    assert [answer for answer, _ in await root_answers(draft.conversation_id)] == [_REPLACEMENT]

    # The agent itself still runs without either, and its saved assignments are unchanged.
    calls, reviews = len(lab.calls), len(guardrail_model.requests)
    await lab.chat()
    assert lab.calls[calls:] and not any("calculator" in _tool_names(call) for call in lab.calls[calls:])
    assert len(guardrail_model.requests) == reviews
    assert await _assignments(lab.agent_id) == saved


async def test_a_draft_lane_calls_its_added_tool_and_a_fork_saves_its_setup(lab, monkeypatch) -> None:  # noqa: F811
    slug = await _response_guardrail(monkeypatch)
    (calculator,) = await _tool_ids("calculator")
    guardrail_model = GuardrailModel()
    monkeypatch.setattr(llm_evaluator, "call_guardrail_model", guardrail_model)
    _calculating(lab)
    saved = await _assignments(lab.agent_id)
    changes = {"tools": {"add": [calculator]}, "guardrails": {"assign": [{"id": slug, "settings": None}]}}

    session, draft, summary_id = await _approve_draft(lab.agent_id, lab.user, changes)
    stored = session.messages[0].responses[1]
    assert stored.setup is not None and stored.setup.requested.model_dump(mode="json")["guardrails"] == {
        "assign": [{"id": slug, "settings": None}],
        "remove": [],
    }
    await drain_lane_worker(get_current_tenant())

    _, answered = (call for call in lab.calls if "calculator" in _tool_names(call))
    assert "4" in _outputs(answered)["calculator"]
    assert guardrail_model.evaluated("Two plus two is four.")
    assert [answer for answer, _ in await root_answers(draft.conversation_id)] == ["Two plus two is four."]
    assert await _assignments(lab.agent_id) == saved

    lab.app.include_router(agent_lab.router, prefix="/api/v1")
    promote = f"/api/v1/agent-lab/sessions/{session.id}/messages/{summary_id}/responses/{draft.id}/promote"
    forked = await lab.client.post(promote, json={"destination": "fork", "name": "Calculating" + uuid4().hex})
    assert forked.status_code == 201, forked.text
    fork_id = forked.json()["agent_id"]
    source_tools, source_guardrails = await _live(lab.agent_id)
    assert await _live(fork_id) == (source_tools | {calculator}, source_guardrails | {slug})
    fork = await (await get_database()).get_agent(fork_id)
    assert fork.metadata["candidate_setup"]["fingerprint"] == stored.setup.fingerprint
    assert await _assignments(lab.agent_id) == saved

    # A source that changed after the lane ran is not saved over.
    (other,) = await _tool_ids("create_artifact")
    await AgentCatalogStore(await get_database()).assign_tool_to_agent(lab.agent_id, other)
    stale = await lab.client.post(promote, json={"destination": "fork", "name": "Stale" + uuid4().hex})
    assert stale.status_code == 409, stale.text
    assert stale.json()["code"] == "agent_lab_promotion_config_conflict"


async def test_an_evaluated_candidate_applies_its_tool_and_guardrail_to_the_source_and_rolls_back(
    lab,  # noqa: F811
    monkeypatch,
) -> None:
    slug = await _response_guardrail(monkeypatch)
    (calculator,) = await _tool_ids("calculator")
    monkeypatch.setattr(llm_evaluator, "call_guardrail_model", GuardrailModel())
    _calculating(lab)
    before = await _live(lab.agent_id)
    created = await lab.create(
        await lab.body({"tools": {"add": [calculator]}, "guardrails": {"assign": [{"id": slug}]}}, mode="isolated")
    )
    assert created["candidates"][1]["overrides"]["guardrails"]["assign"] == [{"id": slug, "settings": None}]
    baseline, changed = await lab.execute(created["id"])
    assert (baseline["status"], changed["status"]) == ("completed", "completed"), (baseline["error"], changed["error"])
    assert await _live(lab.agent_id) == before

    run = f"/api/v1/evals/runs/{created['id']}"
    adopted = await lab.client.post(f"{run}/configurations/1/adopt", json={"name": "Adopted" + uuid4().hex})
    assert adopted.status_code == 201, adopted.text
    assert await _live(adopted.json()["agent_id"]) == (before[0] | {calculator}, before[1] | {slug})

    revision = (await (await get_database()).get_agent(lab.agent_id)).revision
    applied = await lab.client.post(
        f"{run}/configurations/1/apply", json={"request_id": str(uuid4()), "expected_revision": revision}
    )
    assert applied.status_code == 200, applied.text
    assert await _live(lab.agent_id) == (before[0] | {calculator}, before[1] | {slug})
    change = applied.json()["source_change"]
    rolled_back = await lab.client.post(
        f"/api/v1/agents/{lab.agent_id}/lab-source-changes/{change['id']}/rollback",
        json={"request_id": str(uuid4()), "expected_revision": change["after_revision"]},
    )
    assert rolled_back.status_code == 200, rolled_back.text
    assert await _live(lab.agent_id) == before


async def test_a_members_own_ui_created_agent_is_a_lab_candidate_for_every_member(lab_tenant) -> None:  # noqa: F811
    creator = authenticated_principal_fixture(user_id=canonical_test_user_id("lab-creator"), tenant_name=lab_tenant)
    member = authenticated_principal_fixture(user_id=canonical_test_user_id("lab-member"), tenant_name=lab_tenant)
    admin = authenticated_principal_fixture(
        user_id=canonical_test_user_id("lab-admin"), tenant_name=lab_tenant, token_scopes=("agentflow:admin",)
    )
    created = await AgentConfigurationService.create_agent(
        user_id=creator.user_id,
        audit_principal=creator,
        name="LabDraft" + uuid4().hex,
        description="A member's own agent",
        parent_ids=[],
        tool_ids=[],
        kb_ids=[],
        skill_ids=[],
        artifact_ids=[],
        guardrail_ids=[],
    )
    actor = [creator]
    async with _client(actor) as client:
        for principal in (creator, member, admin):
            actor[0] = principal
            listed = await client.get("/api/v1/agent-lab/candidates")
            assert listed.status_code == 200, listed.text
            assert created.id in {c["id"] for c in listed.json()["candidates"]}
    session = await agent_lab.create_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(candidate_ids=[created.id], title="Own agent"), creator
    )
    assert [candidate.agent_id for candidate in session.candidates] == [created.id]


async def test_anyone_forks_a_setup_with_what_they_may_assign_but_only_its_owner_drafts_or_applies_it(
    lab_tenant,  # noqa: F811
) -> None:
    owner = authenticated_principal_fixture(user_id=canonical_test_user_id("lab-owner"), tenant_name=lab_tenant)
    other = authenticated_principal_fixture(user_id=canonical_test_user_id("lab-other"), tenant_name=lab_tenant)
    agent_id = await _member_agent(owner)
    (calculator,) = await _tool_ids("calculator")
    owners_tool = str((await private_tool(owner)).id)

    with pytest.raises(ApiError) as drafted:
        await _approve_draft(agent_id, other, {"tools": {"add": [calculator]}})
    assert drafted.value.status_code == 403

    async def setup_response(tool_ids: list[str]) -> str:
        """A completed setup lane in the other member's session; only the owner could have drafted it."""
        setup = await resolve_candidate_setup(
            ResourceChanges(tools=ResourceChange(add=tool_ids)),
            [],
            [],
            db=await get_database(),
            agent_id=agent_id,
            principal=owner,
            location="resource_changes",
            saved_on="source",
        )
        return await _completed_setup_response(other, agent_id, setup)

    saved = await _assignments(agent_id)
    shared_path, private_path = await setup_response([calculator]), await setup_response([owners_tool])
    source_body = {
        "destination": "source",
        "request_id": str(uuid4()),
        "expected_source_revision": 1,
        "evaluation_run_id": "unvalidated-run",
        "candidate_position": 0,
    }
    async with _client([other]) as client:
        forked = await client.post(shared_path, json={"name": "OtherSetupFork" + uuid4().hex})
        hidden = await client.post(private_path, json={"name": "HiddenToolFork" + uuid4().hex})
        applied = await client.post(shared_path, json=source_body)
    assert forked.status_code == 201, forked.text
    fork_id = forked.json()["agent_id"]
    assert calculator in (await _live(fork_id))[0]
    assert (await (await get_database()).get_agent(fork_id)).created_by_user_id == other.user_id
    assert (hidden.status_code, hidden.json()["code"]) == (422, "eval_candidate_settings_invalid"), hidden.text
    assert owners_tool in hidden.json()["message"]
    assert (applied.status_code, applied.json()["code"]) == (403, "agent_configuration_forbidden"), applied.text
    assert await _assignments(agent_id) == saved


async def _completed_setup_response(principal: Any, agent_id: str, setup: Any) -> str:
    """The promotion path of a completed lane in ``principal``'s Lab session that ran ``setup``."""
    session = await agent_lab.start_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(candidate_ids=[agent_id], title="Setup promotion"),
        principal,
    )
    candidate = session.candidates[0]
    conversation = await ConversationService.get_conversation(session.id)
    fingerprints = await agent_lab_sessions.dispatched_source_fingerprints(conversation, [agent_id])
    response = agent_lab_sessions.AgentLabStoredMessageResponse(
        candidate_id=candidate.id,
        message_id="lane_" + uuid4().hex,
        source_config_fingerprint=fingerprints[agent_id],
        setup=setup,
    )
    message_id = "msg_" + uuid4().hex
    await agent_lab_session_state._persist_agent_lab_message(
        session_id=session.id,
        message_id=message_id,
        prompt="Question",
        stored_responses=[response],
        tool_behavior=session.tool_behavior,
    )
    async with (await get_database()).async_session_factory() as sql, sql.begin():
        sql.add(
            ConversationRun(
                id=str(uuid4()),
                conversation_id=candidate.conversation_id,
                message_id=response.message_id,
                status="completed",
            )
        )
    return f"/api/v1/agent-lab/sessions/{session.id}/messages/{message_id}/responses/{candidate.id}/promote"
