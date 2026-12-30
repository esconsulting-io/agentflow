"""Changed tool contracts use product admission and real trace evidence, never another execution/judge lane."""

import copy
import json
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from agentflow_core.bundled.tools.basic.calculator import calculator
from agentflow_core.evals.regression import IncomparableRuns
from scripts.eval import tool_selection_study as study
from scripts.eval.product import ProductEvalClient
from tests.unit.scripts.eval.test_product_regression import receipt

ROOT = Path(__file__).resolve().parents[4]
DATASET = ROOT / "agentflow_core/bundled/eval_datasets/local/bundled_tool_selection.json"


MODELS = {
    "chat": "openai/gpt-5.4",
    "responses": "openai/gpt-5.4",
    "anthropic": "anthropic/claude-sonnet-4-6",
    "bedrock": "bedrock/anthropic.claude-sonnet-5-5",
    "openrouter": "openrouter/openai/gpt-5.4",
}


def native_snapshot(definitions, wire="chat", *, revised=False):
    from agentflow_core.llm.providers.anthropic import anthropic_request_body
    from agentflow_core.llm.providers.bedrock import _converse_payload
    from agentflow_core.llm.providers.chat import ChatRequest
    from agentflow_core.llm.providers.responses import tools_to_responses_format

    tools = copy.deepcopy(definitions)
    model = MODELS[wire]
    parameters = {"messages": [{"role": "user", "content": "Fixture request"}], "tools": tools, "max_tokens": 128}
    if wire in {"anthropic", "bedrock", "openrouter"}:
        tools[-1]["cache_control"] = {"type": "ephemeral", "ttl": "1h" if revised else "5m"}
    if wire == "responses":
        url = "https://api.openai.com/v1/responses"
        body = {"model": "gpt-5.4", "input": [], "tools": tools_to_responses_format(tools)}
    elif wire == "anthropic":
        url = "https://api.anthropic.com/v1/messages"
        body = anthropic_request_body(ChatRequest(model=model, parameters=parameters), stream=False)
    elif wire == "bedrock":
        url = (
            "https://bedrock-runtime.us-east-1.amazonaws.com/model/"
            + quote(model.removeprefix("bedrock/"), safe="")
            + "/converse-stream"
        )
        body = _converse_payload(ChatRequest(model=model, parameters=parameters))
    else:
        url = (
            "https://openrouter.ai/api/v1/chat/completions"
            if wire == "openrouter"
            else "https://api.openai.com/v1/chat/completions"
        )
        body = {"model": model.removeprefix("openrouter/"), "messages": [], "tools": tools}
        if wire == "openrouter":
            body["provider"] = {"order": ["revised-route" if revised else "baseline-route"], "allow_fallbacks": False}
    if wire in {"chat", "responses"}:
        body["prompt_cache_key"] = "revised-cache" if revised else "baseline-cache"
    return {
        "tools": copy.deepcopy(definitions),
        "params": {"provider_request_representation": "native_http_json_request"},
        "provider_request": {"method": "POST", "url": url, "body": body},
    }


@pytest.fixture
def contract(tmp_path):
    before = {
        "schema_version": 1,
        "api_origin": "https://baseline.test",
        "source_revision": "a" * 40,
        "source_files": {
            "agentflow_core/bundled/tools/basic/calculator.py": "b" * 64,
            "agentflow_core/bundled/eval_environments/tool_selection/ENVIRONMENT.json": "e" * 64,
        },
        "tools": {"calculator": copy.deepcopy(calculator.get().get_tool_definition())},
    }
    after = copy.deepcopy(before)
    after.update(api_origin="https://candidate.test", source_revision="c" * 40)
    after["source_files"]["agentflow_core/bundled/tools/basic/calculator.py"] = "d" * 64
    after["tools"]["calculator"]["function"]["description"] += " Revised arithmetic guidance."
    before_path, after_path = tmp_path / "before.json", tmp_path / "after.json"
    before_path.write_text(json.dumps(before))
    after_path.write_text(json.dumps(after))
    planned = study.plan(before, after, DATASET)
    questions = planned["question_set_request"]["questions"]
    baseline = receipt("baseline", tuple("pass" for _ in questions))
    candidate = receipt("candidate", tuple("pass" for _ in questions))
    traces, snapshots = {}, {}
    choices = {
        "calculator_power": ("calculator", {"number1": 7, "number2": 3, "operator": "^"}),
        "stats_columns": (
            "python_stats",
            {"dataset": "cr_0123456789ab", "columns": ["revenue"], "include_correlations": False},
        ),
        "analysis_grouping": (
            "execute_code",
            {
                "dataset": "cr_0123456789ab",
                "language": "python",
                "code": "result = df.groupby('region')['revenue'].sum().to_dict()",
            },
        ),
    }
    for run, catalog, fingerprint in [(baseline, before, "a" * 64), (candidate, after, "b" * 64)]:
        run["agent_configuration"] = {"agent_id": "agent-fixture", "fingerprint": fingerprint}
        for question, selected in zip(run["questions"], questions, strict=True):
            question.update(copy.deepcopy(selected))
            attempt = question["candidate_attempts"][0]
            attempt["model_id"] = "openai/gpt-5.4"
            conversation = f"{run['id']}-{selected['scenario_id']}"
            attempt["conversation_id"] = conversation
            root = conversation + "-root"
            common = {"root_call_id": root, "parent_call_id": root}
            parts = [
                {
                    **common,
                    "seq": 2,
                    "part_type": "agent_text",
                    "call_id": root,
                    "parent_call_id": None,
                    "content": "Fixture answer",
                    "extra_metadata": {"final_response": True},
                }
            ]
            if selected["scenario_id"] in choices:
                name, arguments = choices[selected["scenario_id"]]
                parts.insert(
                    0,
                    {
                        **common,
                        "seq": 1,
                        "part_type": "tool_request",
                        "call_id": root + "-tool",
                        "tool_name": name,
                        "input_data": copy.deepcopy(arguments),
                    },
                )
            snapshots[conversation + "-usage"] = native_snapshot(
                [catalog["tools"]["calculator"]], revised=run["id"] == "candidate"
            )
            traces[conversation] = {
                "conversation_id": conversation,
                "calls": [
                    {
                        "call_id": root,
                        "usage_event_key": conversation + "-usage",
                        "request_snapshot_metadata": {"usage_event_key": conversation + "-usage"},
                        "usage": {
                            "call_id": root,
                            "agent_name": "MainAgent",
                            "model_name": "openai/gpt-5.4",
                            "accounting_contract_version": 1,
                            "total_cost_usd": "0",
                            "adjustments": [],
                            "duration_ms": 1,
                            "created_at": "2026-11-29T00:00:00",
                        },
                        "child_parts": parts,
                    }
                ],
            }
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(json.dumps({"schema_version": 1, "api_origin": before["api_origin"], "run": baseline}))
    request_path = tmp_path / "request.json"
    request_path.write_text(
        json.dumps(
            {
                "question_set_ids": ["saved-study"],
                "agent_id": "agent-fixture",
                "max_cost_usd": "0.25",
                "candidates": [{"model_id": "openai/gpt-5.4", "reasoning": {"mode": "omitted"}}],
            }
        )
    )
    args = study.parse_args(
        [
            "run",
            "--baseline-catalog",
            str(before_path),
            "--candidate-catalog",
            str(after_path),
            "--dataset-file",
            str(DATASET),
            "--baseline-origin",
            before["api_origin"],
            "--candidate-origin",
            after["api_origin"],
            "--baseline",
            str(baseline_path),
            "--request-file",
            str(request_path),
            "--idempotency-key",
            "reviewed-study",
            "--confirm-model-calls",
            "--output",
            str(tmp_path / "report.json"),
        ]
    )
    requests, accepted = [], {}
    state = {"lose_acceptance": False, "snapshots": snapshots, "withheld": set()}

    def server(request):
        requests.append((request.method, request.url.host, request.url.path, request.headers.get("Idempotency-Key")))
        assert request.headers["Authorization"] == (
            "Bearer baseline-token" if request.url.host == "baseline.test" else "Bearer candidate-token"
        )
        if request.url.path.endswith("/trace"):
            return httpx.Response(200, json=traces[request.url.path.split("/")[-2]])
        if request.url.path.endswith("/request-snapshot"):
            conversation, call_id = request.url.path.split("/")[-4], request.url.path.split("/")[-2]
            key = request.url.params["usage_event_key"]
            if key in state["withheld"]:
                return httpx.Response(403, json={"detail": {"code": "artifact_private_snapshot_withheld"}})
            if key not in snapshots:
                return httpx.Response(404, json={"detail": "Request snapshot not found"})
            return httpx.Response(
                200,
                json={
                    "conversation_id": conversation,
                    "call_id": call_id,
                    "source": "llm_request_snapshots",
                    "snapshot": snapshots[key],
                },
            )
        if state.get("refuse_saved_reads") and (
            request.url.path.endswith("/environments") or "/question-sets/" in request.url.path
        ):
            return httpx.Response(404, json={"detail": "Saved set changed after acceptance"})
        if request.url.path.endswith("/environments"):
            return httpx.Response(
                200,
                json={
                    "environments": [
                        {
                            "name": "tool_selection",
                            "live_tools": state.get("live_tools", []),
                            "mocked_tools": ["calculator", "python_stats", "execute_code"],
                        }
                    ]
                },
            )
        if "/question-sets/" in request.url.path:
            if state.get("change_request"):
                changed = json.loads(request_path.read_bytes())
                changed["max_cost_usd"] = "0.50"
                request_path.write_text(json.dumps(changed))
            if state.get("change_baseline"):
                changed = json.loads(baseline_path.read_bytes())
                changed["run"]["agent_configuration"]["fingerprint"] = "9" * 64
                baseline_path.write_text(json.dumps(changed))
            return httpx.Response(200, json={"id": "saved-study", "questions": questions})
        if request.url.path.endswith("/preflight"):
            return httpx.Response(200, json={"budget_status": "available", "max_cost_usd": "0.25"})
        if request.method == "POST":
            key = request.headers["Idempotency-Key"]
            accepted.setdefault(key, "candidate")
            if state["lose_acceptance"]:
                state["lose_acceptance"] = False
                raise httpx.ReadError("Lost accepted response", request=request)
            return httpx.Response(200, json={"id": accepted[key]})
        assert request.url.path == "/api/v1/evals/runs/candidate"
        return httpx.Response(200, json=candidate)

    clients = [
        ProductEvalClient(origin, token, transport=httpx.MockTransport(server))
        for origin, token in [(before["api_origin"], "baseline-token"), (after["api_origin"], "candidate-token")]
    ]
    try:
        yield args, before, after, planned, traces, candidate, clients, requests, accepted, state
    finally:
        for client in clients:
            client.close()


@pytest.mark.parametrize("wire", ["chat", "responses", "anthropic", "bedrock", "openrouter"])
def test_changed_tool_study_recovers_product_acceptance_and_reports_actual_argument_delta(contract, wire):
    args, before, after, planned, traces, candidate, clients, requests, accepted, state = contract
    baseline = json.loads(args.baseline.read_bytes())
    body = json.loads(args.request_file.read_bytes())
    body["candidates"][0]["model_id"] = MODELS[wire]
    args.request_file.write_text(json.dumps(body))
    for run in [baseline["run"], candidate]:
        for question in run["questions"]:
            question["candidate_attempts"][0]["model_id"] = MODELS[wire]
    args.baseline.write_text(json.dumps(baseline))
    for conversation, trace in traces.items():
        key = conversation + "-usage"
        state["snapshots"][key] = native_snapshot(
            state["snapshots"][key]["tools"], wire, revised=conversation.startswith("candidate")
        )
        trace["calls"][0]["usage"]["model_name"] = MODELS[wire]
    if wire == "chat":
        for trace in traces.values():
            auxiliary = copy.deepcopy(trace["calls"][0])
            auxiliary["usage"].update(
                call_id=auxiliary["usage"]["call_id"] + "-embedding",
                model_name="openai/text-embedding-3-large",
                metadata={"operation": "embedding"},
            )
            auxiliary.update(request_snapshot_metadata=None, child_parts=[])
            trace["calls"].append(auxiliary)
    traces["candidate-calculator_power"]["calls"][0]["child_parts"][0]["input_data"]["number1"] = 3
    state["lose_acceptance"] = True
    with pytest.raises(httpx.ReadError):
        study.run(args, before_client=clients[0], after_client=clients[1])
    state["refuse_saved_reads"] = True
    result, code = study.run(args, before_client=clients[0], after_client=clients[1])
    assert code == 1 and result["status"] == "regression"
    assert result["regressions"] == ["calculator_power:turn:1:calculator"]
    assert result["per_tool"]["calculator"]["selection_pass"] == {
        "samples": 4,
        "baseline": 1,
        "candidate": 1,
        "delta": 0,
    }
    assert result["per_tool"]["calculator"]["arguments_pass"] == {
        "samples": 1,
        "baseline": 1,
        "candidate": 0,
        "delta": -1,
    }
    assert result["per_tool"]["calculator"]["contract_pass"]["delta"] == -0.25
    assert result["baseline"]["configuration_fingerprint"] == "a" * 64
    assert result["candidate"]["configuration_fingerprint"] == "b" * 64
    assert {row["product_verdict"] for row in result["candidate"]["rows"]} == {"pass"}
    before_metadata = {
        entry["metadata_sha256"]
        for entries in result["baseline"]["native_request_metadata"].values()
        for entry in entries
    }
    after_metadata = {
        entry["metadata_sha256"]
        for entries in result["candidate"]["native_request_metadata"].values()
        for entry in entries
    }
    assert before_metadata != after_metadata
    assert {
        entry["protocol"] for entries in result["candidate"]["native_request_metadata"].values() for entry in entries
    } == {"converse" if wire == "bedrock" else "chat" if wire == "openrouter" else wire}
    assert accepted == {"reviewed-study": "candidate"}
    assert len([request for request in requests if request[0] == "POST" and request[2].endswith("/preflight")]) == 1
    sidecar = json.loads(args.output.with_suffix(".study.json").read_text())
    assert sidecar["predicate_sidecar"][0]["turns"][0]["required_tool_arguments"]["calculator"]["properties"][
        "number1"
    ] == {"const": 7}
    request_count = len(requests)
    again, again_code = study.run(args, before_client=clients[0], after_client=clients[1])
    assert again == result and again_code == code
    assert all(request[0] == "GET" for request in requests[request_count:])
    offline = study.parse_args(
        [
            "compare",
            "--baseline-catalog",
            str(args.baseline_catalog),
            "--candidate-catalog",
            str(args.candidate_catalog),
            "--dataset-file",
            str(DATASET),
            "--baseline-origin",
            args.baseline_origin,
            "--candidate-origin",
            args.candidate_origin,
            "--baseline",
            str(args.baseline),
            "--candidate-receipt",
            str(args.output.with_suffix(".candidate.json")),
            "--baseline-traces",
            str(args.output.with_suffix(".baseline-traces.json")),
            "--candidate-traces",
            str(args.output.with_suffix(".candidate-traces.json")),
            "--output",
            str(args.output),
        ]
    )
    request_count = len(requests)
    offline_result, offline_code = study.compare_archives(offline)
    assert offline_result == result and offline_code == code
    assert len(requests) == request_count
    args.output.with_suffix(".study.json").unlink()
    with pytest.raises(IncomparableRuns, match="original predicate sidecar"):
        study.run(args, before_client=clients[0], after_client=clients[1])
    assert len(requests) == request_count


@pytest.mark.parametrize(
    "invalid",
    [
        "request_changed",
        "baseline_changed",
        "logical_only",
        "partial_native",
        "server_tool",
        "ambiguous_frame",
        "missing_before",
        "wrong_before",
        "missing_after",
        "withheld_before",
        "wrong_after",
        "sidecar",
        "saved_questions",
        "origin",
        "zero_cap",
        "different_agent",
        "different_model",
        "live_environment",
        "changed_fixture",
        "incomplete_trace",
        "negative_only",
        "uncovered",
    ],
)
def test_study_refuses_missing_source_or_predicate_evidence_instead_of_reporting_selection_quality(contract, invalid):
    args, before, after, planned, traces, candidate, clients, requests, accepted, state = contract
    expected = "provider"
    queued = invalid.endswith("after")
    snapshots = state["snapshots"]
    if invalid.startswith("missing"):
        side = "baseline" if invalid.endswith("before") else "candidate"
        del snapshots[f"{side}-calculator_power-usage"]
    elif invalid == "withheld_before":
        state["withheld"].add("baseline-calculator_power-usage")
    elif invalid.startswith("wrong"):
        side = "baseline" if invalid.endswith("before") else "candidate"
        snapshots[f"{side}-calculator_power-usage"]["provider_request"]["body"]["tools"][0]["function"][
            "description"
        ] = "Unbound source"
    elif invalid in {"request_changed", "baseline_changed"}:
        state["change_request" if invalid == "request_changed" else "change_baseline"] = True
        expected = "changed before product admission"
    elif invalid == "logical_only":
        snapshots["baseline-calculator_power-usage"]["provider_request"] = None
    elif invalid == "partial_native":
        auxiliary = copy.deepcopy(traces["baseline-calculator_power"]["calls"][0])
        auxiliary.update(request_snapshot_metadata=None, child_parts=[])
        traces["baseline-calculator_power"]["calls"].append(auxiliary)
    elif invalid == "server_tool":
        snapshots["baseline-calculator_power-usage"]["provider_request"]["body"]["tools"].append({"type": "web_search"})
    elif invalid == "ambiguous_frame":
        snapshots["baseline-calculator_power-usage"]["provider_request"]["body"]["tools"][0]["name"] = (
            "ambiguous-flat-name"
        )
    elif invalid == "sidecar":
        args.output.with_suffix(".study.json").write_text(json.dumps({**planned, "dataset_sha256": "0" * 64}))
        expected = "sidecar"
    elif invalid == "saved_questions":
        planned["question_set_request"]["questions"][0]["turns"][0]["question"] = "Changed reference prompt"
        # Server fixture owns the saved questions; plans are regenerated from the immutable dataset.
        expected = "Saved question sets"
    elif invalid == "origin":
        args.baseline_origin = "https://another.test"
        expected = "API origins"
    elif invalid in {"zero_cap", "different_agent", "different_model"}:
        body = json.loads(args.request_file.read_bytes())
        if invalid == "zero_cap":
            body["max_cost_usd"] = "0"
            expected = "positive explicit"
        elif invalid == "different_agent":
            body["agent_id"] = "other-agent"
            expected = "baseline agent"
        else:
            body["candidates"][0]["model_id"] = "openai/gpt-4.1"
            expected = "baseline model"
        args.request_file.write_text(json.dumps(body))
    elif invalid == "live_environment":
        state["live_tools"] = ["calculator"]
        expected = "mock-only environments"
    elif invalid == "changed_fixture":
        after["source_files"]["agentflow_core/bundled/eval_environments/tool_selection/ENVIRONMENT.json"] = "0" * 64
        args.candidate_catalog.write_text(json.dumps(after))
        expected = "Fixture source"
    elif invalid == "incomplete_trace":
        traces["baseline-calculator_power"]["calls"][0]["child_parts"].pop()
        expected = "final response"
    elif invalid == "negative_only":
        cases = [case for case in json.loads(DATASET.read_bytes()) if case["id"] != "calculator_power"]
        args.dataset_file = args.output.with_name("negative-only.json")
        args.dataset_file.write_text(json.dumps(cases))
        expected = "lack reviewed probes"
    else:
        after["tools"]["unknown_tool"] = {
            "type": "function",
            "function": {"name": "unknown_tool", "description": "New", "parameters": {}},
        }
        args.candidate_catalog.write_text(json.dumps(after))
        expected = "lack reviewed probes"
    error = ValueError if invalid in {"uncovered", "negative_only", "zero_cap"} else IncomparableRuns
    with pytest.raises(error, match=expected):
        study.run(args, before_client=clients[0], after_client=clients[1])
    assert bool(accepted) is queued


def test_unchanged_model_facing_contract_skips_study_without_any_product_requests(contract):
    args, before, after, planned, traces, candidate, clients, requests, accepted, state = contract
    after["tools"] = copy.deepcopy(before["tools"])
    args.candidate_catalog.write_text(json.dumps(after))
    result, code = study.run(args, before_client=clients[0], after_client=clients[1])
    assert code == 0 and result["status"] == "not_required"
    assert requests == [] and accepted == {}


def test_schema_diff_keeps_boolean_and_numeric_enum_values_distinct(contract):
    args, before, after, planned, traces, candidate, clients, requests, accepted, state = contract
    after["tools"] = copy.deepcopy(before["tools"])
    before["tools"]["calculator"]["function"]["parameters"]["properties"]["flag"] = {"enum": [0]}
    after["tools"]["calculator"]["function"]["parameters"]["properties"]["flag"] = {"enum": [False]}
    result = study.plan(before, after, DATASET)
    assert result["changed_tools"] == ["calculator"]
    assert requests == []
