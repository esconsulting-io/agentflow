"""A candidate runs its agent with a different setup, and nobody else does.

PostgreSQL, the evaluation worker, the chat runtime, the tools and the KB index are real. Only the model provider,
the embedder and the source file store are scripted.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
import hashlib
import json
import re
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from agentflow_core.app import agent_chat_execution
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.candidate_setup import resolve_candidate_setup
from agentflow_core.app.endpoints import (
    agent_lab_evaluations,
    agent_lab_source_changes,
    evals as evals_endpoint,
    evaluation_configurations,
    knowledge_bases_catalog,
    prompts as prompts_endpoint,
    shared,
    tools as tools_endpoint,
)
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.batch import job_store
from agentflow_core.batch.job_store import mark_completed, mark_processing
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import get_async_session, get_current_tenant, get_database
from agentflow_core.database.prompt_store import PromptStore
from agentflow_core.database.proposed_assignments import proposed_setup_payload, proposed_setup_scope
from agentflow_core.evals.context import job_setup_scope
from agentflow_core.evals.datasets import EvaluationQuestionInput, QuestionTurn
from agentflow_core.evals.question_set_persistence import EvaluationQuestionSetInput
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from agentflow_core.knowledge.kb_persistence import build_kb_cache_fingerprint
from agentflow_core.knowledge.source_files import (
    SourceFileInput,
    begin_source_processing,
    register_source_files_in_session,
)
from agentflow_core.llm.providers import litellm_transport
from agentflow_core.models.candidate_config_overrides import ResourceChange, ResourceChanges
from agentflow_core.prompts.catalog import append_prompt_block_ids
from agentflow_core.prompts.catalog_projection import load_agent_prompt_block_catalog
from agentflow_core.prompts.prompt_config_service import get_prompt_config_service
from agentflow_core.tools.tool_service import ToolService
from agentflow_core.utils.async_tasks import drain_background_tasks
from agentflow_core.workers import agent_jobs as processor, batch_worker
from tests.fixtures.internal_proxy import configure_test_internal_proxy
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.test_manager_wait_runtime import _function_call, _tool_names

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]

_MODEL = "openai/gpt-5.4"
_LOW = {"mode": "effort", "effort": "low"}
_PASS = '{"verdict":"pass","reason":"Right.","turns":[{"turn":1,"verdict":"pass","reason":"Right."}]}'
_POLICY = b"# Supplier policy\n\nSuppliers must report every incident to the procurement desk within nineteen hours.\n"
_SKILL = {
    "name": "supplier-checks",
    "description": "Drafted supplier checks",
    "body": "Drafted instructions.",
    "files": {"references/steps.md": "Drafted step list"},
}
Script = Callable[[dict[str, Any]], Awaitable[list[SimpleNamespace]]]


def _text(value: str) -> list[SimpleNamespace]:
    return [SimpleNamespace(type="response.output_text.delta", output_index=0, delta=value)]


def _outputs(call: dict[str, Any]) -> dict[str, str]:
    """Each called tool's result in this request, by tool name."""
    names = {item["call_id"]: item["name"] for item in call["input"] if item.get("type") == "function_call"}
    return {
        names[item["call_id"]]: str(item["output"])
        for item in call["input"]
        if item.get("type") == "function_call_output"
    }


def _prompt(call: dict[str, Any]) -> str:
    return json.dumps(call["input"]) + str(call.get("instructions"))


class _Lab:
    """One evaluated agent, its API client and a provider that answers judges and runs ``script`` for the agent."""

    def __init__(self, state: Any, app: FastAPI, client: AsyncClient, user: Any) -> None:
        self.app = app
        self.agent_id, self.child_name, self.client, self.user = state.agent_id, state.child_name, client, user
        self.calls: list[dict[str, Any]] = []
        self.script: Script = self._answer

    async def _answer(self, _call: dict[str, Any]) -> list[SimpleNamespace]:
        return _text("Plain answer.")

    async def provider(self, **call: Any) -> Any:
        if "format" in (call.get("text") or {}):
            events = _text(_PASS)
        else:
            self.calls.append(call)
            events = await self.script(call)

        async def chunks():
            usage = SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15)
            response = SimpleNamespace(id="resp_" + uuid4().hex, status="completed", output=[], usage=usage)
            yield SimpleNamespace(type="response.created", response=response)
            for event in events:
                yield event
            yield SimpleNamespace(type="response.completed", response=response)

        return chunks()

    async def chat(self) -> dict[str, Any]:
        response = await agent_chat_execution.execute_agent_chat(
            request=BaseAgentRequest(message="Live question", stream=False, message_id="m" + uuid4().hex),
            id=self.agent_id,
            current_user=self.user,
            credentials=None,
        )
        await drain_background_tasks(timeout=10)
        return response

    async def body(
        self,
        *overrides: dict[str, Any] | None,
        mode: str | None = "live",
        baseline: bool = True,
        required: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """A run request with one changed candidate per ``overrides``, after the unchanged one unless ``baseline`` is
        false. Every candidate costs a full turn and a judge call, so leave out a baseline the test does not read."""
        question = EvaluationQuestionInput(
            turns=[
                QuestionTurn(question="Candidate question", expected_answer="x", required_tool_calls=list(required))
            ],
            scenario_id="setup" if mode is not None else None,
            tool_effects_mode=mode,
        )
        question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=self.user.user_id,
            question_set=EvaluationQuestionSetInput(name="Setup " + uuid4().hex, questions=[question]),
        )
        candidate = {"model_id": _MODEL, "reasoning": _LOW}
        changed = [
            {**candidate, "label": f"Changed {position}", "overrides": change}
            for position, change in enumerate(overrides, start=1)
        ]
        return {
            "question_set_ids": [question_set_id],
            "agent_id": self.agent_id,
            "judge": {"model_id": _MODEL, "reasoning": _LOW},
            "candidates": [{**candidate, "label": "Baseline"}, *changed] if baseline else changed,
        }

    async def create(self, body: dict[str, Any]) -> dict[str, Any]:
        """Create the run, acknowledging the tools with effects preflight lists as a launcher's confirmation does."""
        preflight = await self.client.post("/api/v1/evals/runs/preflight", json=body)
        assert preflight.status_code == 200, preflight.text
        body = {**body, "acknowledged_tool_effects": preflight.json()["tool_effects_to_acknowledge"]}
        created = await self.client.post("/api/v1/evals/runs", json=body, headers={"Idempotency-Key": uuid4().hex})
        assert created.status_code == 202, created.text
        return created.json()

    async def execute(self, run_id: str) -> list[dict[str, Any]]:
        """Run the created evaluation as its worker does and return its attempts by candidate position."""
        run = await EvaluationRunService.get_run(run_id=run_id)
        assert run is not None and run.active_job_id
        ownership = await mark_processing(run.active_job_id)
        assert ownership is not None
        await evals_endpoint.execute_evaluation_run(
            run_id=run_id,
            current_user=self.user,
            pending_items=await job_store.get_pending_items(run.active_job_id, limit=10),
            ownership=ownership,
        )
        assert await mark_completed(ownership)
        await drain_background_tasks(timeout=10)
        read = (await self.client.get(f"/api/v1/evals/runs/{run_id}")).json()
        return sorted(read["questions"][0]["candidate_attempts"], key=lambda a: a["candidate_position"])


async def _rows(statement: str, **params: Any) -> list[Any]:
    async with get_async_session() as session:
        result = await session.execute(sa.text(statement), params)
        rows = list(result.all()) if result.returns_rows else []
        await session.commit()
        return rows


async def _saved_setup(agent_id: str) -> list[Any]:
    tables = ("agent_tools", "agent_skills", "agent_artifacts", "agent_knowledge_bases")
    query = " UNION ALL ".join(f"SELECT to_jsonb(a)::text FROM {t} a WHERE agent_id = :agent" for t in tables)  # noqa: S608
    agent = await _rows("SELECT to_jsonb(a)::text FROM agents a WHERE id = :agent", agent=agent_id)
    return sorted(await _rows(query, agent=agent_id)) + agent


@pytest.fixture
async def lab(funded_agent_runtime, monkeypatch):
    state = funded_agent_runtime
    # Bootstrap also gives the agent this state just created its default prompt blocks.
    await bootstrap_tenant(await get_database())
    registry = DatabaseBackedRegistry(cache_enabled=True)
    for module in (shared, evals_endpoint):
        monkeypatch.setattr(module, "get_agent_registry", lambda: registry)
    user = authenticated_principal_fixture(
        user_id=state.owner, tenant_name=get_current_tenant(), token_scopes=("agentflow:admin",)
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    for router in (
        evals_endpoint.router,
        evaluation_configurations.router,
        agent_lab_evaluations.router,
        agent_lab_source_changes.router,
    ):
        app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[evals_endpoint.get_current_principal] = lambda: user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        lab = _Lab(state, app, client, user)
        monkeypatch.setattr(litellm_transport.litellm, "aresponses", lab.provider)
        yield lab


async def _tool_ids(*names: str) -> list[str]:
    tools = {tool.name: str(tool.id) for tool in await ToolService.list_tools_by_names(list(names))}
    return [tools[name] for name in names]


async def _assigned_skill(lab: _Lab) -> str:
    """A saved skill of the agent's that a candidate's unsaved skill of the same name replaces."""
    skill_id = str(uuid4())
    await _rows(
        "INSERT INTO skills (id, name, description, body, frontmatter) "
        "VALUES (CAST(:id AS uuid), :name, 'Saved supplier checks', 'Saved instructions.', '{}')",
        id=skill_id,
        name=_SKILL["name"],
    )
    db = await get_database()
    await AgentCatalogStore(db).assign_skill(lab.agent_id, skill_id)
    return skill_id


@pytest.fixture
async def policy_kb(lab, monkeypatch, tmp_path):
    """A searchable knowledge base holding one short document."""

    async def embed(_self, documents, batch_size=256):
        return [[0.1] * 1536 for _ in documents]

    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", embed)
    kb = make_knowledge_base(
        name="Supplier policy " + uuid4().hex[:8], description="Supplier rules", tenant=get_current_tenant()
    )
    await kb.save_to_database()
    source = SourceFileInput(
        document_id="policy",
        object_key=f"knowledge_bases/{kb.id}/policy.md",
        source_file="original/policy.md",
        original_filename="policy.md",
        media_type="text/markdown",
        size_bytes=len(_POLICY),
        checksum_sha256=hashlib.sha256(_POLICY).hexdigest(),
    )
    async with get_async_session() as session:
        versions = await register_source_files_in_session(session, kb_id=UUID(kb.id), sources=[source], state="queued")
        await session.commit()
    (record,) = await begin_source_processing(
        kb_id=UUID(kb.id), versions=versions, processing_fingerprint=build_kb_cache_fingerprint(kb)
    )
    path = tmp_path / "policy.md"
    path.write_bytes(_POLICY)
    assert await kb.build_or_load(force_rebuild=True, managed_sources={str(path): record}) == {"policy"}
    return kb


async def test_candidate_runs_its_whole_setup_live_and_isolated_and_saves_none_of_it(lab, policy_kb) -> None:
    # Start without visual assignments so the candidate alone adds the table and its editor.
    db = await get_database()
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(session, lab.agent_id, artifact_ids=[])
        await session.commit()
    saved_skill = await _assigned_skill(lab)
    calculator, save_as_file = await _tool_ids("calculator", "save_as_file")
    ((table_type,),) = await _rows("SELECT id::text FROM artifacts WHERE name = 'table' AND archived_at IS NULL")
    table = {"title": "Deadlines", "columns": [{"key": "hours", "label": "Hours"}], "rows": [{"hours": 19}]}

    async def script(call):
        if "calculator" not in _tool_names(call):
            return _text("Plain answer.")
        if not _outputs(call):
            return [
                *_function_call(0, "calculator", {"number1": 2, "number2": 2, "operator": "+"}),
                *_function_call(1, "load_skill", {"skill_name": _SKILL["name"], "file_path": "references/steps.md"}),
                *_function_call(2, "load_artifact_spec", {"name": "table"}),
                *_function_call(3, "retrieval", {"query": "incident", "search_type": "keyword"}),
                *(
                    _function_call(4, "save_as_file", {"ref": "art_missing", "format": "csv"})
                    if "save_as_file" in _tool_names(call)
                    else []
                ),
                *_function_call(5, lab.child_name, {"message": "Delegated check", "blocking": True}),
            ]
        handle = re.search(r'"cite": "(c\d+)"', _outputs(call)["retrieval"])
        return _text(f'Nineteen hours <cite ref="{handle and handle[1]}"/>. <table>{json.dumps(table)}</table>')

    lab.script = script
    saved = await _saved_setup(lab.agent_id)
    overrides = {
        "tools": {"add": [calculator, save_as_file]},
        "skills": {"unsaved": [_SKILL]},
        "artifact_types": {"add": [table_type]},
        "knowledge_bases": {"add": [policy_kb.id]},
        "prompt_blocks": {"unsaved": [{"name": "house_rule", "body": "Cite the policy.", "message": "system"}]},
    }
    body = await lab.body(overrides)
    preflight = (await lab.client.post("/api/v1/evals/runs/preflight", json=body)).json()
    assert preflight["added_tools_with_effects"] == ["update_artifact"]
    assert "save_as_file" in preflight["added_tools_with_undeclared_effects"]
    assert not {"calculator", "retrieval", "load_artifact_spec", "read_kb_document"} & set(
        preflight["added_tools_with_undeclared_effects"]
    )

    # Only a live question runs tools with effects, so only a live run must acknowledge them.
    expected = sorted({*preflight["added_tools_with_effects"], *preflight["added_tools_with_undeclared_effects"]})
    assert preflight["tool_effects_to_acknowledge"] == expected
    unacknowledged = await lab.client.post("/api/v1/evals/runs", json=body, headers={"Idempotency-Key": uuid4().hex})
    assert unacknowledged.status_code == 422, unacknowledged.text
    refusal = unacknowledged.json()
    assert refusal["message"] == (
        "acknowledged_tool_effects must name exactly the tools preflight lists in tool_effects_to_acknowledge, "
        f"now {expected}"
    )
    assert refusal["details"] == {"tool_effects_to_acknowledge": expected}
    isolated_body = await lab.body(overrides, mode=None, baseline=False)
    isolated_preflight = (await lab.client.post("/api/v1/evals/runs/preflight", json=isolated_body)).json()
    assert isolated_preflight["tool_effects_to_acknowledge"] == []

    async def completed(created: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
        """Execute ``created``; its changed attempt and the results of that attempt's tools."""
        recorded = created["candidates"][-1]["overrides"]
        assert recorded["tools"] == {"add": [calculator, save_as_file], "remove": []}
        assert recorded["skills"]["unsaved"][0]["files"] == _SKILL["files"]
        assert recorded["knowledge_bases"]["add"] == [policy_kb.id]
        lab.calls.clear()
        attempts = await lab.execute(created["id"])
        assert len(attempts) == len(created["candidates"])
        assert {attempt["status"] for attempt in attempts} == {"completed"}, [a["error"] for a in attempts]
        changed = attempts[-1]

        first, answered = (call for call in lab.calls if "calculator" in _tool_names(call))
        assert {"retrieval", "read_kb_document", "load_artifact_spec", "update_artifact"} <= _tool_names(first)
        for offered in ("Drafted supplier checks", policy_kb.name, "Cite the policy.", "table"):
            assert offered in _prompt(first)
        assert "Saved supplier checks" not in _prompt(first)
        results = _outputs(answered)
        assert "4" in results["calculator"] and "Drafted step list" in results["load_skill"]
        assert "columns" in results["load_artifact_spec"] and "nineteen hours" in results["retrieval"]
        assert "Nineteen hours" in changed["candidate_answer"] and policy_kb.id in changed["candidate_answer"]
        artifacts = await _rows(
            "SELECT artifact_type FROM artifact_instances WHERE conversation_id = :c", c=changed["conversation_id"]
        )
        assert [kind for (kind,) in artifacts] == ["table"]

        # Neither the baseline nor the sub-agent the candidate called sees any of it.
        others = [call for call in lab.calls if "calculator" not in _tool_names(call)]
        for call in others:
            assert not {"calculator", "retrieval", "save_as_file"} & _tool_names(call)
            assert policy_kb.name not in _prompt(call) and "Drafted supplier checks" not in _prompt(call)
            assert "Cite the policy." not in _prompt(call)
        assert [lab.child_name in _tool_names(call) for call in others].count(False) == 1
        assert len(others) == len(attempts)
        assert await _saved_setup(lab.agent_id) == saved
        return changed, results

    isolated = await lab.client.post("/api/v1/evals/runs", json=isolated_body, headers={"Idempotency-Key": uuid4().hex})
    assert isolated.status_code == 202, isolated.text
    _, results = await completed(isolated.json())
    assert "save_as_file" not in results
    # A manual question has no scenario ID. Its frozen policy must still survive Run again.
    replay = await lab.client.post("/api/v1/evals/runs/preflight", json=_run_again(lab, isolated.json()))
    assert replay.status_code == 200, replay.text
    assert replay.json()["tool_effects_to_acknowledge"] == []

    created = await lab.create(body)
    changed, results = await completed(created)
    assert "art_missing" in results["save_as_file"]
    unsaved_rows = await _rows("SELECT id::text FROM skills WHERE name = :name", name=_SKILL["name"])
    assert unsaved_rows == [(saved_skill,)]

    # Saving the unsaved skill would replace the agent's saved namesake, so the candidate cannot be saved; Lab can
    # still improve it, running the skill as the candidate did.
    run = f"/api/v1/evals/runs/{created['id']}"
    for path, payload in (
        (f"{run}/configurations/1/adopt", {"name": "Copy"}),
        (f"{run}/configurations/1/apply", {"request_id": str(uuid4()), "expected_revision": 1}),
    ):
        refused = await lab.client.post(path, json=payload)
        assert (refused.status_code, refused.json()["code"]) == (409, "eval_candidate_setup_not_saveable"), refused.text
    improved = await lab.client.post(f"{run}/attempts/{changed['id']}/lab")
    assert improved.status_code == 201, improved.text
    assert improved.json()["candidates"][0]["setup"]["requested"]["skills"]["unsaved"][0]["name"] == _SKILL["name"]
    assert await _saved_setup(lab.agent_id) == saved


async def test_a_candidate_and_a_live_chat_at_the_same_time_share_nothing(lab, policy_kb) -> None:
    await _assigned_skill(lab)
    (calculator,) = await _tool_ids("calculator")
    overrides = {
        "tools": {"add": [calculator]},
        "skills": {"unsaved": [_SKILL]},
        "knowledge_bases": {"add": [policy_kb.id]},
    }

    async def overlap(*, candidate_first: bool) -> None:
        # The run's unchanged baseline builds its agent at the same moment as the candidate.
        created = await lab.create(await lab.body(overrides))
        candidate_waiting, live_waiting = asyncio.Event(), asyncio.Event()

        async def script(call):
            # Each chat is held at the provider until the other, built meanwhile, has reached it too.
            mine, other = (
                (candidate_waiting, live_waiting)
                if "calculator" in _tool_names(call)
                else (live_waiting, candidate_waiting)
            )
            if "Live question" in _prompt(call) or "calculator" in _tool_names(call):
                mine.set()
                await asyncio.wait_for(other.wait(), 30)
            return _text("Plain answer.")

        lab.script = script
        evaluation = partial(lab.execute, created["id"])
        first, second, ready = (
            (evaluation, lab.chat, candidate_waiting) if candidate_first else (lab.chat, evaluation, live_waiting)
        )
        leading = asyncio.create_task(first())
        await asyncio.wait_for(ready.wait(), 30)
        trailing = asyncio.create_task(second())
        results = await asyncio.gather(leading, trailing)
        attempts = results[0] if candidate_first else results[1]
        assert [attempt["status"] for attempt in attempts] == ["completed", "completed"]

    def checked_calls() -> tuple[int, int]:
        """How many calls ran the candidate's setup and how many the saved one; none may show the other's."""
        proposed = [call for call in lab.calls if "calculator" in _tool_names(call)]
        saved = [call for call in lab.calls if "calculator" not in _tool_names(call)]
        for call in proposed:
            assert "Drafted supplier checks" in _prompt(call) and policy_kb.name in _prompt(call)
            assert "Saved supplier checks" not in _prompt(call)
        for call in saved:
            assert "Saved supplier checks" in _prompt(call) and "Drafted supplier checks" not in _prompt(call)
            assert policy_kb.name not in _prompt(call) and "retrieval" not in _tool_names(call)
        return len(proposed), len(saved)

    await overlap(candidate_first=True)
    assert checked_calls() == (1, 2)
    await overlap(candidate_first=False)
    assert checked_calls() == (2, 4)

    lab.script = lab._answer
    await lab.chat()
    assert checked_calls() == (2, 5)


async def test_a_resource_changed_after_creation_fails_only_the_candidate_that_adds_it(lab, policy_kb) -> None:
    skill_id = str(uuid4())
    await _rows(
        "INSERT INTO skills (id, name, description, body, frontmatter) "
        "VALUES (CAST(:id AS uuid), :name, 'Added', 'Added instructions.', '{}')",
        id=skill_id,
        name="added-" + skill_id[:8],
    )
    ((metric_type,),) = await _rows("SELECT id::text FROM artifacts WHERE name = 'metric' AND archived_at IS NULL")
    changes = (
        ("skills", "UPDATE skills SET body = 'Edited.' WHERE id = CAST(:id AS uuid)", skill_id),
        ("artifact_types", "UPDATE artifacts SET body = body || ' Edited.' WHERE id = CAST(:id AS uuid)", metric_type),
        (
            "knowledge_bases",
            "UPDATE knowledge_bases SET archived_at = now() WHERE id = CAST(:id AS uuid)",
            policy_kb.id,
        ),
    )
    created = await lab.create(
        await lab.body(*({resources: {"add": [resource_id]}} for resources, _, resource_id in changes))
    )
    for _, change, resource_id in changes:
        await _rows(change, id=resource_id)
    baseline, *changed = await lab.execute(created["id"])
    assert baseline["status"] == "completed", baseline["error"]
    assert len(changed) == len(changes)
    for attempt, (resources, _, _) in zip(changed, changes, strict=True):
        assert attempt["status"] == "failed" and "changed after the run was created" in attempt["error"], resources


async def test_a_setup_the_agent_could_not_be_saved_with_is_refused(lab) -> None:
    """Fails when the launch accepts such a setup, or reports anything but a validation error naming the reason; the
    last case is a private tool whose creator did not create the agent."""
    skill_id = await _assigned_skill(lab)
    calculator, loader = await _tool_ids("calculator", "load_skill")
    missing = str(uuid4())
    for overrides, reason in (
        ({"tools": {"remove": [loader]}}, "Skills"),
        ({"tools": {"remove": [calculator]}}, "does not have"),
        ({"tools": {"add": [loader]}}, "already has"),
        ({"skills": {"add": [skill_id]}}, "already has"),
        ({"tools": {"add": [missing]}}, missing),
        ({"skills": {"add": [missing]}}, missing),
        ({"artifact_types": {"add": [missing]}}, missing),
        ({"skills": {"unsaved": [{**_SKILL, "required_tools": ["no_such_tool"]}]}}, "no_such_tool"),
        ({"prompt_blocks": {"add": ["no_such_block"]}}, "no_such_block"),
    ):
        refused = await lab.client.post("/api/v1/evals/runs/preflight", json=await lab.body(overrides))
        assert refused.status_code == 422 and reason in refused.json()["message"], (overrides, refused.text)
    # A knowledge base the launcher cannot change is refused as the knowledge base routes refuse it.
    hidden = {"knowledge_bases": {"remove": [missing]}}
    refused = await lab.client.post("/api/v1/evals/runs/preflight", json=await lab.body(hidden))
    assert (refused.status_code, refused.json()["code"]) == (404, "knowledge_base_not_found"), refused.text

    tool = await ToolService.create_tool(
        is_public=False,
        user_id=f"auth0|private-tool-{uuid4().hex[:8]}",
        name=f"private_candidate_{uuid4().hex[:10]}",
        description="Private to its creator",
        function_code="export function run() { return 0; }",
        auth="service",
        sandbox_mode="sugarbun",
        export_name="run",
        param_names=[],
        args_schema={"type": "object", "properties": {}, "additionalProperties": False},
    )
    try:
        refused = await lab.client.post(
            "/api/v1/evals/runs/preflight", json=await lab.body({"tools": {"add": [tool.id]}})
        )
        assert (refused.status_code, refused.json()["code"]) == (422, "eval_candidate_settings_invalid"), refused.text
        assert tool.id in refused.json()["message"] and "private" in refused.json()["message"]
    finally:
        await _rows("DELETE FROM tools WHERE id = CAST(:id AS uuid)", id=tool.id)


async def test_a_setup_takes_the_permission_saving_it_takes(lab) -> None:
    """Whoever may save a change to the agent may test it, and whoever may not gets the save route's refusal."""
    calculator, loader = await _tool_ids("calculator", "load_skill")
    kb = make_knowledge_base(name="Supplier policy", description="Supplier rules", tenant=get_current_tenant())
    await kb.save_to_database()
    await AgentCatalogStore(await get_database()).assign_knowledge_base(lab.agent_id, kb.id)
    block = (await _unassigned_prompt_block(lab)).id
    for router in (tools_endpoint.router, knowledge_bases_catalog.router, prompts_endpoint.router):
        lab.app.include_router(router, prefix="/api/v1")
    allowed = await lab.client.post(
        "/api/v1/evals/runs/preflight", json=await lab.body({"tools": {"add": [calculator]}})
    )
    assert allowed.status_code == 200, allowed.text

    member = authenticated_principal_fixture(user_id=lab.user.user_id, tenant_name=get_current_tenant())
    lab.app.dependency_overrides[evals_endpoint.get_current_principal] = lambda: member
    lab.app.dependency_overrides[get_current_user] = lambda: member
    agent = f"/api/v1/agents/{lab.agent_id}"
    for change, save in (
        ({"tools": {"add": [calculator]}}, lab.client.put(f"{agent}/tools/{calculator}")),
        ({"tools": {"remove": [loader]}}, lab.client.delete(f"{agent}/tools/{loader}")),
        ({"knowledge_bases": {"remove": [kb.id]}}, lab.client.delete(f"{agent}/knowledge-bases/{kb.id}")),
        (
            {"prompt_blocks": {"add": [block]}},
            lab.client.put(
                f"{agent}/prompt-blocks",
                json={"prompt_block_ids": [block], "expected_revision": 1, "expected_catalog_revision": "0" * 64},
            ),
        ),
    ):
        refused_save = await save
        denied = await lab.client.post("/api/v1/evals/runs/preflight", json=await lab.body(change))
        assert refused_save.status_code == 403, refused_save.text
        assert (denied.status_code, denied.json()) == (403, refused_save.json()), denied.text


async def _prompt_blocks(lab: _Lab) -> tuple[list[str], list[Any]]:
    """The agent's composed block ids for the lab user, and its prompt block catalog."""
    config = await (await get_prompt_config_service()).get_effective_prompt_config(
        agent_id=lab.agent_id, user_id=lab.user.user_id
    )
    catalog = await load_agent_prompt_block_catalog(
        (await AgentDefinitionStore(await get_database()).get_agent(lab.agent_id)).name,
        owner_agent_id=lab.agent_id,
        role=ExecutionType.AGENT,
    )
    return list(config["block_ids"]), catalog


async def _unassigned_prompt_block(lab: _Lab) -> Any:
    composed, catalog = await _prompt_blocks(lab)
    return next(b for b in catalog if b.available and b.source_kind == "literal" and b.id not in composed and b.body)


async def test_saved_blocks_removals_and_earlier_lab_selections(lab) -> None:
    """A saved block joins by id and an unsaved one replaces its namesake; stored Lab attempts keep their shape."""
    skill_id = await _assigned_skill(lab)
    composed, catalog = await _prompt_blocks(lab)
    added = await _unassigned_prompt_block(lab)
    replaced = next(b for b in catalog if b.id in composed and b.source_kind == "literal" and b.body)
    created = await lab.create(
        await lab.body(
            {
                "skills": {"remove": [skill_id]},
                "prompt_blocks": {
                    "add": [added.id],
                    "unsaved": [{"name": replaced.id, "body": "Replacement text.", "message": "system"}],
                },
            },
            baseline=False,
        )
    )
    change = created["candidates"][0]["overrides"]["prompt_blocks"]
    assert (change["add"], change["remove"], change["unsaved"][0]["name"]) == ([added.id], [], replaced.id)
    (changed,) = await lab.execute(created["id"])
    assert changed["status"] == "completed", changed["error"]
    (call,) = (call for call in lab.calls if "Replacement text." in _prompt(call))
    excerpt = json.dumps(added.body.strip().splitlines()[0])[1:-1]
    assert excerpt in _prompt(call) and "Saved supplier checks" not in _prompt(call)
    assert json.dumps(replaced.body.strip().splitlines()[0])[1:-1] not in _prompt(call)

    await _rows(
        "UPDATE evaluation_candidate_attempts SET request_overrides = CAST(:overrides AS jsonb) WHERE id = :id",
        id=changed["id"],
        overrides=json.dumps({"selected_tools": [], "skills": [skill_id], "temperature": 1.0}),
    )
    read = (await lab.client.get(f"/api/v1/evals/runs/{created['id']}")).json()
    (earlier,) = read["questions"][0]["candidate_attempts"]
    assert earlier["overrides"]["selected_tools"] == [] and earlier["overrides"]["skills"] == [skill_id]
    assert earlier["overrides"]["runtime_overrides"] == {"temperature": 1.0}


async def test_running_again_resolves_the_setup_for_the_agent_and_launcher_now(lab) -> None:
    (calculator,) = await _tool_ids("calculator")
    saved = await _saved_setup(lab.agent_id)
    source = await lab.create(await lab.body({"tools": {"add": [calculator]}}, baseline=False))
    again = _run_again(lab, source)
    created = await lab.create(again)
    assert created["candidates"][0]["overrides"]["tools"] == {"add": [calculator], "remove": []}
    (changed,) = await lab.execute(created["id"])
    assert changed["status"] == "completed", changed["error"]
    assert ["calculator" in _tool_names(call) for call in lab.calls] == [True]
    assert await _saved_setup(lab.agent_id) == saved

    # The agent has the tool now, so adding it again is a change no save could make.
    await _rows(
        "INSERT INTO agent_tools (agent_id, tool_id, config, archived_at, assignment_source) VALUES (:agent, "
        "CAST(:tool AS uuid), '{}', NULL, 'user')",
        agent=lab.agent_id,
        tool=calculator,
    )
    refused = await lab.client.post("/api/v1/evals/runs", json=again, headers={"Idempotency-Key": uuid4().hex})
    assert refused.status_code == 422 and "already has" in refused.json()["message"], refused.text

    member = authenticated_principal_fixture(user_id=lab.user.user_id, tenant_name=get_current_tenant())
    lab.app.dependency_overrides[evals_endpoint.get_current_principal] = lambda: member
    await _rows(
        "DELETE FROM agent_tools WHERE agent_id = :agent AND tool_id = CAST(:tool AS uuid)",
        agent=lab.agent_id,
        tool=calculator,
    )
    denied = await lab.client.post("/api/v1/evals/runs", json=again, headers={"Idempotency-Key": uuid4().hex})
    assert (denied.status_code, denied.json()["code"]) == (403, "agent_configuration_forbidden"), denied.text


def _run_again(lab: _Lab, source: dict[str, Any]) -> dict[str, Any]:
    return {
        "source_run_id": source["id"],
        "agent_id": lab.agent_id,
        "candidates": [
            {"model_id": _MODEL, "reasoning": _LOW, "source_candidate_position": position}
            for position in range(len(source["candidates"]))
        ],
    }


async def test_running_again_refuses_a_saved_block_archived_or_composed_since(lab) -> None:
    block = "house_rule_" + uuid4().hex[:8]
    ((row_id,),) = await _rows(
        "INSERT INTO prompt_blocks (name, body, message) VALUES (:name, 'Cite the policy.', 'system') RETURNING id",
        name=block,
    )
    again = _run_again(lab, await lab.create(await lab.body({"prompt_blocks": {"add": [block]}})))
    await _rows("UPDATE prompt_blocks SET archived_at = now() WHERE id = :id", id=row_id)
    refused = await lab.client.post("/api/v1/evals/runs/preflight", json=again)
    assert refused.status_code == 422 and "unavailable" in refused.json()["message"], refused.text

    await _rows("UPDATE prompt_blocks SET archived_at = NULL WHERE id = :id", id=row_id)
    assert (await lab.client.post("/api/v1/evals/runs/preflight", json=again)).status_code == 200
    composed, _ = await _prompt_blocks(lab)
    await _rows(
        "INSERT INTO prompt_configs (id, agent_id, user_id, block_ids, configuration_source) "
        "VALUES (gen_random_uuid(), :agent, NULL, CAST(:blocks AS jsonb), 'tenant_custom') "
        "ON CONFLICT (agent_id) WHERE user_id IS NULL DO UPDATE SET block_ids = EXCLUDED.block_ids, "
        "configuration_source = EXCLUDED.configuration_source",
        agent=lab.agent_id,
        blocks=json.dumps([*composed, block]),
    )
    refused = await lab.client.post("/api/v1/evals/runs/preflight", json=again)
    assert refused.status_code == 422 and "already has" in refused.json()["message"], refused.text


async def test_a_background_tool_job_runs_under_the_setup_it_was_dispatched_with(lab) -> None:
    """The queued job carries its run's setup, and the worker checks the tool against that setup."""
    (calculator,) = await _tool_ids("calculator")
    resolved = await resolve_candidate_setup(
        ResourceChanges(tools=ResourceChange(add=[calculator])),
        [],
        [],
        db=await get_database(),
        agent_id=lab.agent_id,
        principal=lab.user,
        location="candidates.1.overrides",
        saved_on="source",
    )
    assert resolved is not None
    setup = resolved.recorded
    assert setup.proposed is not None
    with proposed_setup_scope(setup.proposed):
        dispatched, other_agent = proposed_setup_payload(lab.agent_id), proposed_setup_payload(lab.child_name)
    assert other_agent is None
    for payload, has_tool in ((dispatched, True), (None, False)):
        with job_setup_scope(payload):
            agent = await processor._load_async_job_parent_agent(lab.agent_id)
        assert ("calculator" in agent._active_tool_assignment_names) is has_tool


def _act_as(lab: _Lab, principal: Any) -> None:
    lab.user = principal
    lab.app.dependency_overrides[evals_endpoint.get_current_principal] = lambda: principal


async def _rerun(lab: _Lab, path: str, acknowledged: list[str] | None) -> Any:
    body = None if acknowledged is None else {"acknowledged_tool_effects": acknowledged}
    return await lab.client.post(path, json=body, headers={"Idempotency-Key": uuid4().hex})


async def test_a_rerun_takes_what_launching_the_candidate_takes(lab) -> None:
    """Rerunning resolves the recorded setup for whoever reruns it, and acknowledges its live tools with effects.

    Prompt settings of the user who reruns a candidate are not what the candidate recorded, and change nothing.
    """
    (save_as_file,) = await _tool_ids("save_as_file")
    body = await lab.body({"tools": {"add": [save_as_file]}})
    acknowledged = (await lab.client.post("/api/v1/evals/runs/preflight", json=body)).json()[
        "tool_effects_to_acknowledge"
    ]
    assert "save_as_file" in acknowledged
    created = await lab.create(body)
    _, changed = await lab.execute(created["id"])
    run = f"/api/v1/evals/runs/{created['id']}"
    reruns = (f"{run}/candidate-attempts/{changed['id']}/rerun", f"{run}/questions/{changed['question_id']}/rerun")

    admin = lab.user
    _act_as(lab, authenticated_principal_fixture(user_id=admin.user_id, tenant_name=get_current_tenant()))
    for path in reruns:
        denied = await _rerun(lab, path, acknowledged)
        assert (denied.status_code, denied.json()["code"]) == (403, "agent_configuration_forbidden"), denied.text
    _act_as(lab, admin)
    for path in reruns:
        unacknowledged = await _rerun(lab, path, None)
        assert unacknowledged.status_code == 422, unacknowledged.text
        refusal = unacknowledged.json()
        assert refusal["message"] == (
            "acknowledged_tool_effects must name exactly the tools with effects the rerun's live questions run, now "
            f"{acknowledged}"
        )
        assert refusal["details"] == {"tool_effects_to_acknowledge": acknowledged}

    other = authenticated_principal_fixture(
        user_id="other-" + uuid4().hex, tenant_name=get_current_tenant(), token_scopes=("agentflow:admin",)
    )
    composed, _ = await _prompt_blocks(lab)
    await _rows(
        "INSERT INTO prompt_configs (id, agent_id, user_id, block_ids, configuration_source) "
        "VALUES (gen_random_uuid(), :agent, :user, CAST(:blocks AS jsonb), 'user_override')",
        agent=lab.agent_id,
        user=other.user_id,
        blocks=json.dumps(composed[:-1]),
    )
    _act_as(lab, other)
    rerun = await _rerun(lab, reruns[0], acknowledged)
    assert rerun.status_code == 202, rerun.text
    attempts = await lab.execute(created["id"])
    (again,) = [a for a in attempts if a["attempt_number"] == 2]
    assert (again["candidate_position"], again["status"]) == (1, "completed"), again["error"]
    assert sorted("save_as_file" in _tool_names(call) for call in lab.calls) == [False, True, True]


async def test_a_sub_agent_that_inherits_the_agents_tools_inherits_the_proposed_ones(lab, monkeypatch) -> None:
    """A sub-agent runs with the tools the setup adds, inside the candidate's turn and as a background job."""
    configure_test_internal_proxy(monkeypatch)
    (calculator,) = await _tool_ids("calculator")
    await _rows(
        "INSERT INTO agent_subagents (parent_id, child_id, archived_at) SELECT :parent, id, NULL FROM agents "
        "WHERE name = 'DefaultSubAgent'",
        parent=lab.agent_id,
    )

    async def script(call):
        if {"DefaultSubAgent", "calculator"} <= _tool_names(call) and not _outputs(call):
            return [
                *_function_call(0, "DefaultSubAgent", {"message": "Foreground check", "blocking": True}),
                *_function_call(1, "DefaultSubAgent", {"message": "Background check", "blocking": False}),
            ]
        return _text("Plain answer.")

    lab.script = script
    created = await lab.create(await lab.body({"tools": {"add": [calculator]}}, mode="isolated", baseline=False))

    def inherited(message: str) -> bool:
        (child,) = [
            call for call in lab.calls if message in _prompt(call) and "DefaultSubAgent" not in _tool_names(call)
        ]
        return "calculator" in _tool_names(child)

    (changed,) = await lab.execute(created["id"])
    assert changed["status"] == "completed", changed["error"]
    assert inherited("Foreground check")
    ((job_id,),) = await _rows(
        "SELECT id FROM batch_jobs WHERE metadata->'config'->>'tool_name' = 'DefaultSubAgent' "
        "AND metadata->'config'->>'conversation_id' = :conversation",
        conversation=changed["conversation_id"],
    )
    ((recorded,),) = await _rows(
        "SELECT request_overrides FROM evaluation_candidate_attempts WHERE id = :id", id=changed["id"]
    )
    job = await job_store.get_job(job_id)
    assert job is not None and job["status"] == "queued"
    assert job["metadata"]["config"]["proposed_setup"] == recorded["setup"]["proposed"]
    payload = {**batch_worker._request_payload_from_job(job, job["metadata"]), "operation": "sub_agent_async"}
    await processor.process_async_job(
        job_id, request_payload=payload, tenant_id=get_current_tenant(), user_id=lab.user.user_id
    )
    await drain_background_tasks(timeout=10)
    assert inherited("Background check")


async def _prompt_state(agent_id: str, user_id: str) -> tuple[list[str], dict[tuple[str, str | None], tuple[str, int]]]:
    """The agent's composed block ids, and the body and revision of each live block row it owns or shares."""
    config = await (await get_prompt_config_service()).get_effective_prompt_config(agent_id=agent_id, user_id=user_id)
    rows = await _rows(
        "SELECT name, owner_agent_id, body, revision FROM prompt_blocks "
        "WHERE archived_at IS NULL AND (owner_agent_id = :agent OR owner_agent_id IS NULL)",
        agent=agent_id,
    )
    return list(config["block_ids"]), {(name, owner): (body, revision) for name, owner, body, revision in rows}


async def _compose(agent_id: str, role: ExecutionType, name: str, user: Any) -> None:
    """Add the block ``name`` to the agent's saved composition, after the blocks of its slot."""
    service = await get_prompt_config_service()
    agent = await AgentDefinitionStore(await get_database()).get_agent(agent_id)
    config = await service.get_tenant_prompt_config(agent_id=agent_id)
    assert agent is not None and config is not None
    await service.publish_tenant_prompt_config(
        agent_id=agent_id,
        agent_name=agent.name,
        role=role,
        block_ids=append_prompt_block_ids(
            await load_agent_prompt_block_catalog(agent.name, owner_agent_id=agent_id, role=role),
            list(config.block_ids),
            {name},
        ),
        actor_user_id=user.user_id,
        expected_revision=config.revision,
        block_mutations=[],
    )


async def _apply_replacing(lab: _Lab, replacements: dict[str, str]) -> dict[str, Any]:
    """Run a candidate whose unsaved blocks replace the named ones with the given bodies and apply it in place."""
    lab.calls.clear()
    unsaved = [{"name": name, "body": body, "message": "system"} for name, body in replacements.items()]
    created = await lab.create(await lab.body({"prompt_blocks": {"unsaved": unsaved}}, baseline=False))
    (changed,) = await lab.execute(created["id"])
    assert changed["status"] == "completed", changed["error"]
    assert any(all(body in _prompt(call) for body in replacements.values()) for call in lab.calls)
    revision = (await AgentDefinitionStore(await get_database()).get_agent(lab.agent_id)).revision
    applied = await lab.client.post(
        f"/api/v1/evals/runs/{created['id']}/configurations/0/apply",
        json={"request_id": str(uuid4()), "expected_revision": revision},
    )
    assert applied.status_code == 200, applied.text
    return applied.json()["source_change"]


async def _roll_back(lab: _Lab, receipt: dict[str, Any]) -> None:
    rolled = await lab.client.post(
        f"/api/v1/agents/{lab.agent_id}/lab-source-changes/{receipt['id']}/rollback",
        json={"request_id": str(uuid4()), "expected_revision": receipt["after_revision"]},
    )
    assert rolled.status_code == 200, rolled.text


async def _turn_prompt(lab: _Lab) -> str:
    lab.calls.clear()
    await lab.chat()
    return _prompt(lab.calls[-1])


async def test_applying_replaced_blocks_changes_them_for_this_agent_only_and_rolls_back_exactly(lab) -> None:
    """Fails if applying a candidate whose unsaved blocks replace one of the agent's own blocks and one that other
    agents also use is refused, saves anything but the tested texts, changes the shared block for another agent or in
    the shared catalog, or if rolling it back does not restore both blocks and the composition exactly."""
    composed, catalog = await _prompt_blocks(lab)
    owned = next(
        b for b in catalog if b.id in composed and b.source_kind == "literal" and b.owner_agent_id == lab.agent_id
    )
    owned_line = json.dumps(owned.body.strip().splitlines()[0])[1:-1]
    ((other,),) = await _rows("SELECT id FROM agents WHERE name = :name", name=lab.child_name)
    name = "house_rule_" + uuid4().hex[:8]
    await PromptStore(await get_database()).create_prompt_block(
        name=name,
        description="A rule several agents use",
        message="system",
        block_type="static",
        mode="cached",
        scope="conversation",
        tags=[],
        order=None,
        ttl=None,
        agents=[],
        body="Shared house rule.",
        available=True,
        created_by_user_id=lab.user.user_id,
    )
    for agent_id, role in ((lab.agent_id, ExecutionType.AGENT), (other, ExecutionType.SUB_AGENT)):
        await _compose(agent_id, role, name, lab.user)
    before = await _prompt_state(lab.agent_id, lab.user.user_id)
    other_blocks = (await _prompt_state(other, lab.user.user_id))[0]
    prompt = await _turn_prompt(lab)
    assert "Shared house rule." in prompt and owned_line in prompt

    def texts(state: tuple[list[str], dict[tuple[str, str | None], tuple[str, int]]], owner: str) -> set[str]:
        """The live texts of ``name`` the agent ``owner`` could render: its own and the shared one."""
        return {body for (block, block_owner), (body, _) in state[1].items() if block == name and block_owner == owner}

    def other_rows(state: tuple[list[str], dict[tuple[str, str | None], tuple[str, int]]]) -> dict[Any, Any]:
        """Every live block row but this agent's own text of ``name``."""
        return {key: row for key, row in state[1].items() if key != (name, lab.agent_id)}

    receipt = await _apply_replacing(
        lab,
        {
            owned.id: "Tested replacement of the agent's own block.",
            name: "Tested replacement of the shared rule.",
        },
    )
    applied = await _prompt_state(lab.agent_id, lab.user.user_id)
    # The run rendered each replacement after the agent's configured blocks of its slot; the saved order keeps that.
    assert sorted(applied[0]) == sorted(before[0])
    assert other_rows(applied) == {
        **other_rows(before),
        (owned.id, lab.agent_id): (
            "Tested replacement of the agent's own block.",
            before[1][(owned.id, lab.agent_id)][1] + 1,
        ),
    }
    assert texts(applied, lab.agent_id) == {"Tested replacement of the shared rule."}
    other_state = await _prompt_state(other, lab.user.user_id)
    assert other_state[0] == other_blocks
    assert (
        texts(other_state, other) <= {"Shared house rule."} and other_state[1][(name, None)] == before[1][(name, None)]
    )
    prompt = await _turn_prompt(lab)
    assert "Tested replacement of the shared rule." in prompt and "Shared house rule." not in prompt
    assert "Tested replacement of the agent's own block." in prompt and owned_line not in prompt

    await _roll_back(lab, receipt)
    restored = await _prompt_state(lab.agent_id, lab.user.user_id)
    assert restored[0] == before[0]
    assert {key: body for key, (body, _) in other_rows(restored).items()} == {
        key: body for key, (body, _) in other_rows(before).items()
    }
    assert (
        texts(restored, lab.agent_id) <= {"Shared house rule."} and restored[1][(name, None)] == before[1][(name, None)]
    )
    assert (await _prompt_state(other, lab.user.user_id))[0] == other_blocks
    assert "Shared house rule." in await _turn_prompt(lab)


@pytest.mark.parametrize("mode", [None, "isolated"])
async def test_isolated_required_effect_is_rejected_before_queueing(lab, mode):
    (tool_id,) = await _tool_ids("save_as_file")
    body = await lab.body({"tools": {"add": [tool_id]}}, mode=mode, baseline=False, required=("save_as_file",))
    for path in ("/api/v1/evals/runs/preflight", "/api/v1/evals/runs"):
        response = await lab.client.post(path, json=body, headers={"Idempotency-Key": uuid4().hex})
        assert response.status_code == 422, response.text
        assert "save_as_file" in response.json()["message"] and "saved response" in response.json()["message"]
    assert lab.calls == []
