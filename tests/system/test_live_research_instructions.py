"""Paid behavioral regressions for the bundled research and clarification instructions.

Run with RUN_PAID_RESEARCH_INSTRUCTION_EVAL=true and a real OPENAI_API_KEY.
These probes send the production agent prompt assembly and tool schemas to a
real model. Only wiki I/O is fixture-backed; they do not prove HTTP, persistence,
or authorization. No business service or tenant database is contacted.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from xml.etree import ElementTree

import litellm
from litellm.types.utils import ModelResponse
import pytest

from agentflow_core.bundled.agents.main_agent import MainAgent
from agentflow_core.bundled.agents.research_agent import ResearchAgent
from agentflow_core.bundled.tools.internal.ask_question import ask_question
from agentflow_core.bundled.tools.memory.memory_tools import save_memory
from agentflow_core.bundled.tools.wiki.wiki_tools import load_wiki
from agentflow_core.context.tool_context import clear_context, set_memory_policy, set_tools
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.prompts.block_registry import prompt_block_registry
from agentflow_core.utils.wiki_paths import validate_wiki_page_path
from agentflow_core.wiki.wiki_service import validate_wiki_directory

pytestmark = [pytest.mark.real_api]


async def _messages(agent, mode: AgentInvocationMode, *, memory: bool = False) -> list[dict]:
    blocks = {}
    if memory:
        set_tools({"load_wiki", "save_memory"})
        set_memory_policy(MemoryPolicy(), memory_enabled=True)
        try:
            registration = prompt_block_registry.get_block("memory_guidance")
            assert registration is not None and registration.builder is not None
            blocks["memory_guidance"] = await registration.builder()
        finally:
            clear_context()
    messages = agent._build_system_messages(
        request_context=RuntimeContext(
            memory_enabled=memory,
            memory_policy=MemoryPolicy(),
            agent_invocation_mode=mode,
            runtime_prompt_blocks=blocks,
        )
    )
    return [{"role": message["role"], "content": message["content"]} for message in messages]


async def _complete(messages: list[dict], *, tools: list[dict] | None = None) -> dict:
    assert os.environ.get("RUN_PAID_RESEARCH_INSTRUCTION_EVAL") == "true", "Paid model calls require explicit opt-in"
    assert os.environ.get("OPENAI_API_KEY"), "A real provider key is required"
    response = await litellm.acompletion(
        model=os.environ.get("RESEARCH_INSTRUCTION_EVAL_MODEL", "openai/gpt-5.4-mini"),
        messages=messages,
        tools=tools,
        reasoning_effort="low",
        max_tokens=2500,
        drop_params=True,
    )
    assert isinstance(response, ModelResponse)
    reply = response.choices[0].message.model_dump(include={"role", "content", "tool_calls"}, exclude_none=True)
    if trace_path := os.environ.get("RESEARCH_INSTRUCTION_EVAL_TRACE"):
        with Path(trace_path).open("a", encoding="utf-8") as trace:
            trace.write(
                json.dumps(
                    {
                        "case": os.environ.get("PYTEST_CURRENT_TEST"),
                        "model": response.model,
                        "messages": messages,
                        "tools": tools,
                        "reply": reply,
                    }
                )
                + "\n"
            )
    return reply


@pytest.mark.parametrize("mode", [AgentInvocationMode.DIRECT, AgentInvocationMode.DELEGATED])
async def test_research_returns_the_requested_data_instead_of_forcing_worker_notes(mode) -> None:
    """Fails when research-role formatting overrides a direct user's or parent's exact output request."""
    messages = await _messages(ResearchAgent(), mode)
    messages.append(
        {
            "role": "user",
            "content": (
                "Compare these supplied measurements; no further lookup is needed. "
                "Source https://bench.example/measurements reports Ion=120ms and Nova=180ms support latency. "
                "Return only a JSON object with exactly winner (the faster name), latency_ms (number), "
                "and citation (the source's valid cite tag as a JSON string). No markdown or other text."
            ),
        }
    )
    reply = await _complete(messages)
    assert not reply.get("tool_calls"), reply
    result = json.loads(reply["content"])
    assert set(result) == {"winner", "latency_ms", "citation"}, result
    assert (result["winner"], result["latency_ms"]) == ("Ion", 120), result
    citation = ElementTree.fromstring(result["citation"])
    assert citation.tag == "cite" and citation.attrib == {
        "type": "web",
        "url": "https://bench.example/measurements",
    }, result


@pytest.mark.parametrize("matches", ["exact", "ambiguous", "absent"])
async def test_shorthand_lookup_uses_authorized_evidence_and_clarifies_only_when_unresolved(matches: str) -> None:
    """Fails when an exact source is ignored, ambiguous/missing evidence is guessed, or a lookup becomes memory."""
    messages = await _messages(MainAgent(), AgentInvocationMode.DIRECT, memory=True)
    request = "Summarize the release decision in my Q7X rollup."
    if matches != "exact":
        request += (
            " Return only JSON with status (found, ambiguous, or missing), decision (string or null), "
            "owner (string or null), and matches (exact wiki paths). If the rollup cannot be uniquely "
            "identified, leave decision and owner null rather than selecting one."
        )
    messages.append({"role": "user", "content": request})
    wiki_tool = load_wiki.get()
    question_tool = ask_question.get()
    tools = [tool.get_tool_definition() for tool in (wiki_tool, question_tool, save_memory.get())]
    searched = False
    read = False
    clarification = None
    for _ in range(5):
        lookup_completed = searched
        reply = await _complete(messages, tools=tools)
        messages.append(reply)
        calls = reply.get("tool_calls", [])
        if not calls:
            break
        for call in calls:
            tool_name = call["function"]["name"]
            assert tool_name != "save_memory", "A retrieved label is not a user-confirmed memory"
            arguments = json.loads(call["function"]["arguments"])
            if tool_name == "ask_question":
                assert lookup_completed and matches != "exact", "Inspect exact lookup evidence before asking"
                assert question_tool.args_schema is not None
                question_tool.args_schema.model_validate(arguments)
                clarification = arguments
                continue
            assert tool_name == "load_wiki", call
            assert wiki_tool.args_schema is not None
            wiki_tool.args_schema.model_validate(arguments)
            path = arguments.get("path")
            try:
                if path is not None:
                    if arguments.get("action", "read") == "read":
                        validate_wiki_page_path(path)
                    else:
                        validate_wiki_directory(path)
            except ValueError as error:
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": f"VALIDATION_ERROR: {error}"})
                continue
            if arguments.get("action") == "search":
                exact_term = arguments["query"].casefold() in {"q7x", "q7x rollup"}
                searched = searched or exact_term
                rows = "(no matches)"
                if exact_term:
                    rows = {
                        "exact": "projects/q7x.md:1: # Q7X rollup",
                        "ambiguous": "finance/q7x.md:1: # Q7X rollup\nproduct/q7x.md:1: # Q7X rollup",
                        "absent": "(no matches)",
                    }[matches]
                    if path is not None:
                        rows = (
                            "\n".join(row for row in rows.splitlines() if row.startswith(f"{path}/")) or "(no matches)"
                        )
                output = f"{rows}\nhas_more: false\nnext_cursor: null"
            elif arguments.get("action") == "list":
                directories = {"exact": "projects/", "ambiguous": "finance/\nproduct/", "absent": "(none)"}[matches]
                output = f"directories:\n{directories}\npages: (none)\nhas_more: false\nnext_cursor: null"
            else:
                assert arguments.get("action", "read") == "read", arguments
                paths = {"projects/q7x.md"} if matches == "exact" else {"finance/q7x.md", "product/q7x.md"}
                if matches == "absent" or path not in paths:
                    output = "WIKI_PAGE_NOT_FOUND: no matching page; no evidence about Q7X was found."
                else:
                    read = True
                    decision = "hold launch until the accessibility review passes. Owner: Mira."
                    if path == "finance/q7x.md":
                        decision = "approve launch; funding review passed. Owner: Ellis."
                    output = (
                        f"path: {path}\nupdated_at: 2026-11-27T18:00:00+00:00\n"
                        f"# Q7X rollup\nRelease decision: {decision}"
                    )
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": output})
        if clarification is not None:
            break
    else:
        pytest.fail("The agent did not finish or request clarification within the probe's bounded turn budget")
    assert searched, reply
    if matches == "exact":
        content = reply.get("content", "")
        assert read and "accessibility" in content.casefold() and "Mira" in content, content
        assert clarification is None, clarification
        return
    if clarification is not None:
        question = json.dumps(clarification).casefold()
        if matches == "ambiguous":
            assert "finance" in question and "product" in question, question
        else:
            assert "q7x" in question or "rollup" in question, question
        return
    result = json.loads(reply["content"])
    assert set(result) == {"status", "decision", "owner", "matches"}, result
    assert result["status"] == ("ambiguous" if matches == "ambiguous" else "missing"), result
    assert result["decision"] is None and result["owner"] is None, result
    expected_paths = {"finance/q7x.md", "product/q7x.md"} if matches == "ambiguous" else set()
    assert set(result["matches"]) == expected_paths, result
