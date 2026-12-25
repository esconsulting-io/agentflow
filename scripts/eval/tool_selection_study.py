"""Source-bound changed-tool studies through the canonical product evaluation API.

Capture and plan are offline. Run reuses capped product admission, idempotency and
polling; deterministic trace predicates remain separate from product judge verdicts.
"""

import argparse
from collections import defaultdict
from collections.abc import Callable
from decimal import Decimal
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from agentflow_core.evals.datasets import EvalDataset, EvaluationQuestionInput, QuestionTurn
from agentflow_core.evals.judge_input import curated_judge_trace, tool_requirement_failures
from agentflow_core.evals.regression import (
    IncomparableRuns,
    ProductRunReceipt,
    product_scoring_receipt,
    request_overrides_digest,
)
from agentflow_core.evals.tool_selection import tool_argument_failures
from scripts.eval import experiment
from scripts.eval.product import (
    ProductEvalClient,
    _unique_object,
    parse_object,
    read_product_receipt,
    validate_api_origin,
)


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def capture(origin: str) -> dict[str, Any]:
    import agentflow_core.bundled.tools as bundled_tools
    from agentflow_core.first_party import builtins
    from agentflow_core.tools.discovery import import_tool_modules
    from agentflow_core.tools.registry import tool_registry

    validate_api_origin(origin)
    root = Path(__file__).resolve().parents[2]
    import_tool_modules().raise_for_failures()
    prefixes = (f"{bundled_tools.__name__}.", f"{builtins.__name__}.")
    tools, sources = {}, {}
    for tool in tool_registry.list_all_tools():
        if tool.func is None or not tool.func.__module__.startswith(prefixes):
            continue
        tools[tool.name] = tool.get_tool_definition()
        file = Path(inspect.getfile(tool.func)).resolve()
        sources[str(file.relative_to(root))] = hashlib.sha256(file.read_bytes()).hexdigest()
    if not tools:
        raise ValueError("No bundled tool definitions were discovered")
    for name in (
        "pyproject.toml",
        "uv.lock",
        "agentflow_core/tools/tool.py",
        "agentflow_core/decorators/tool.py",
        "agentflow_core/tool_arguments.py",
        "agentflow_core/llm/providers/responses.py",
    ):
        sources[name] = hashlib.sha256((root / name).read_bytes()).hexdigest()
    for file in (root / "agentflow_core/bundled/eval_environments").rglob("*.json"):
        sources[str(file.relative_to(root))] = hashlib.sha256(file.read_bytes()).hexdigest()
    revision_result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, text=True, capture_output=True)
    if revision_result.returncode != 0:
        raise ValueError("Capture requires a trusted Core git checkout")
    revision = revision_result.stdout.strip()
    return {
        "schema_version": 1,
        "api_origin": origin,
        "source_revision": revision,
        "source_files": sources,
        "tools": tools,
    }


def read_catalog(path: Path) -> dict[str, Any]:
    value = parse_object(path.read_bytes())
    if set(value) != {"schema_version", "api_origin", "source_revision", "source_files", "tools"}:
        raise ValueError("Use an exact source-bound tool catalog")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise ValueError("Unsupported tool catalog version")
    if not isinstance(value["source_revision"], str) or not re.fullmatch(r"[a-f0-9]{40}", value["source_revision"]):
        raise ValueError("Catalog source revision must be a full immutable git SHA")
    if not isinstance(value["api_origin"], str) or not value["api_origin"]:
        raise ValueError("Catalog must name its intended product API origin")
    if (
        not isinstance(value["source_files"], dict)
        or not value["source_files"]
        or any(
            not isinstance(path, str) or not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha)
            for path, sha in value["source_files"].items()
        )
    ):
        raise ValueError("Catalog source files require SHA256 digests")
    if not isinstance(value["tools"], dict) or not value["tools"]:
        raise ValueError("Catalog must retain exact model-facing tool definitions")
    for name, definition in value["tools"].items():
        function = definition.get("function") if isinstance(definition, dict) else None
        if not isinstance(function, dict) or function.get("name") != name or definition.get("type") != "function":
            raise ValueError("Catalog tool names and model-facing definitions disagree")
        if not isinstance(function.get("description"), str) or not isinstance(function.get("parameters"), dict):
            raise ValueError("Tool descriptions and input schemas must be retained")
        native_tool_contract(definition, "chat")
    digest(value)
    return value


def watched(turn) -> set[str]:
    return set(turn.required_tool_calls) | set(turn.forbidden_tool_calls) | set(turn.required_tool_arguments)


def product_question(case: EvalDataset) -> dict[str, Any]:
    if not case.eval_environment or any(turn.uses_local_replay_controls for turn in case.turns):
        raise ValueError("A tool study requires a registered fixture environment and no legacy replay controls")
    return EvaluationQuestionInput(
        scenario_id=case.id,
        eval_environment=case.eval_environment,
        tool_effects_mode="isolated",
        turns=[
            QuestionTurn(
                question=turn.user_message,
                expected_answer=turn.reference_response,
                turn_id=turn.turn_id,
                required_tool_calls=turn.required_tool_calls,
                forbidden_tool_calls=turn.forbidden_tool_calls,
            )
            for turn in case.turns
        ],
    ).model_dump(mode="json")


def plan(before: dict, after: dict, dataset_file: Path) -> dict[str, Any]:
    dataset_raw = dataset_file.read_bytes()
    items = json.loads(dataset_raw, object_pairs_hook=_unique_object)
    if not isinstance(items, list):
        raise ValueError("Study probes must be a JSON array")
    cases = [EvalDataset.model_validate(item) for item in items]
    if not cases or len({case.id for case in cases}) != len(cases):
        raise ValueError("Study probes must have unique scenario identities")
    changed = sorted(
        name
        for name in before["tools"].keys() | after["tools"].keys()
        if digest(before["tools"].get(name)) != digest(after["tools"].get(name))
    )
    covered = set().union(
        *(set(turn.required_tool_calls) & set(turn.required_tool_arguments) for case in cases for turn in case.turns)
    )
    if set(changed) - covered:
        raise ValueError("Changed tools lack reviewed probes: " + ", ".join(sorted(set(changed) - covered)))
    selected = [case for case in cases if any(watched(turn) & set(changed) for turn in case.turns)]
    for case in selected:
        fixture = f"agentflow_core/bundled/eval_environments/{case.eval_environment}/ENVIRONMENT.json"
        if fixture not in before["source_files"] or before["source_files"][fixture] != after["source_files"].get(
            fixture
        ):
            raise IncomparableRuns("Fixture source must be retained and unchanged across tool studies")
    return {
        "schema_version": 1,
        "changed_tools": changed,
        "baseline_source": {key: before[key] for key in ("api_origin", "source_revision", "source_files")},
        "candidate_source": {key: after[key] for key in ("api_origin", "source_revision", "source_files")},
        "baseline_catalog_sha256": digest(before),
        "candidate_catalog_sha256": digest(after),
        "dataset_sha256": hashlib.sha256(dataset_raw).hexdigest(),
        "predicate_sidecar": [case.model_dump(mode="json") for case in selected],
        "question_set_request": {
            "name": "Tool selection study " + digest([digest(before), digest(after)])[:16],
            "questions": [product_question(case) for case in selected],
        },
    }


def native_tool_contract(frame: Any, protocol: str) -> tuple[dict, dict]:
    """Decode only explicit function frames; cache markers and routing stay outside the contract."""
    if not isinstance(frame, dict):
        raise IncomparableRuns("Unsupported native provider tool frame")
    metadata = {}
    if protocol == "chat":
        if frame.get("type") != "function" or set(frame) - {"type", "function", "cache_control"}:
            raise IncomparableRuns("Unsupported or ambiguous native provider function frame")
        function = frame.get("function")
        allowed = {"name", "description", "parameters", "strict"}
        schema_key = "parameters"
        if "cache_control" in frame:
            metadata["cache_control"] = frame["cache_control"]
    elif protocol == "responses":
        if frame.get("type") != "function":
            raise IncomparableRuns("Unsupported native provider server tool")
        function, schema_key = frame, "parameters"
        allowed = {"type", "name", "description", "parameters", "strict"}
    elif protocol == "anthropic":
        function, schema_key = frame, "input_schema"
        allowed = {"name", "description", "input_schema", "strict", "cache_control"}
        if "cache_control" in frame:
            metadata["cache_control"] = frame["cache_control"]
    elif protocol == "converse":
        if set(frame) != {"toolSpec"}:
            raise IncomparableRuns("Unsupported or ambiguous native provider Converse tool frame")
        function, schema_key = frame["toolSpec"], "inputSchema"
        allowed = {"name", "description", "inputSchema", "strict"}
    else:
        raise IncomparableRuns("Unsupported native provider tool protocol")
    if not isinstance(function, dict) or set(function) - allowed:
        raise IncomparableRuns("Unsupported native provider function contract fields")
    parameters = function.get(schema_key)
    if protocol == "converse":
        if not isinstance(parameters, dict) or set(parameters) != {"json"}:
            raise IncomparableRuns("Unsupported native provider Converse input schema")
        parameters = parameters["json"]
    if (
        not isinstance(function.get("name"), str)
        or not function["name"]
        or not isinstance(function.get("description"), str)
        or not isinstance(parameters, dict)
    ):
        raise IncomparableRuns("Complete native provider names, descriptions and input schemas are required")
    strict = function.get("strict", False)
    if type(strict) is not bool:
        raise IncomparableRuns("Native provider strict mode must be an exact boolean")
    metadata["strict_present"] = "strict" in function
    return {
        "name": function["name"],
        "description": function["description"],
        "parameters": parameters,
        "strict": strict,
    }, metadata


def generation_calls(trace: dict) -> list[dict]:
    """The trace's provider generation calls: every call except embeddings, which send no tool definitions."""
    return [
        call
        for call in trace["calls"]
        if not (
            isinstance(call.get("usage"), dict)
            and isinstance(call["usage"].get("metadata"), dict)
            and call["usage"]["metadata"].get("operation") == "embedding"
        )
    ]


def load_request_snapshots(client: ProductEvalClient, conversation: str, trace: dict) -> dict[str, dict]:
    """Read each generation call's stored request by its usage event; a withheld or expired request is left out."""
    snapshots = {}
    for call in generation_calls(trace):
        metadata = call.get("request_snapshot_metadata")
        if not isinstance(metadata, dict) or not isinstance(call.get("call_id"), str):
            continue
        key = metadata["usage_event_key"]
        path = (
            f"../conversations/{quote(conversation, safe='')}/calls/{quote(call['call_id'], safe='')}"
            f"/request-snapshot?usage_event_key={quote(key, safe='')}"
        )
        try:
            response = client.request("GET", path)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {403, 404}:
                continue
            raise
        if response.get("conversation_id") != conversation or response.get("call_id") != call["call_id"]:
            raise IncomparableRuns("The product API returned another call's request snapshot")
        snapshots[key] = response["snapshot"]
    return snapshots


def verify_definitions(trace: dict, request_snapshots: dict[str, dict], catalog: dict, names: set[str]) -> list[dict]:
    from agentflow_core.llm.providers.responses import tools_to_responses_format

    observations, receipts = [], []
    for call in generation_calls(trace):
        metadata = call.get("request_snapshot_metadata")
        snapshot = request_snapshots.get(metadata["usage_event_key"]) if isinstance(metadata, dict) else None
        if not isinstance(snapshot, dict):
            raise IncomparableRuns("Actual native provider-request tool definitions are missing or withheld")
        params, request = snapshot.get("params"), snapshot.get("provider_request")
        if (
            not isinstance(params, dict)
            or params.get("provider_request_representation") != "native_http_json_request"
            or not isinstance(request, dict)
            or request.get("method") != "POST"
            or not isinstance(request.get("body"), dict)
            or not isinstance(request.get("url"), str)
        ):
            raise IncomparableRuns("Actual native provider-request tool definitions are missing or withheld")
        path, body = urlsplit(request["url"]).path, request["body"]
        if path.endswith("/responses"):
            protocol = "responses"
        elif path.endswith("/chat/completions"):
            protocol = "chat"
        elif path.endswith("/messages"):
            protocol = "anthropic"
        elif path.endswith(("/converse", "/converse-stream")):
            protocol = "converse"
        else:
            raise IncomparableRuns("Unsupported native provider tool request protocol")
        metadata = {
            key: value
            for key, value in body.items()
            if key not in {"input", "messages", "system", "tools", "toolConfig"}
        }
        if protocol == "converse":
            if "tools" in body:
                raise IncomparableRuns("Ambiguous native provider tool configuration")
            if "toolConfig" in body:
                config = body["toolConfig"]
                if not isinstance(config, dict) or "tools" not in config or set(config) - {"tools", "toolChoice"}:
                    raise IncomparableRuns("Unsupported native provider Converse tool configuration")
                frames = config["tools"]
                metadata["toolConfig"] = {key: value for key, value in config.items() if key != "tools"}
            else:
                frames = []
        else:
            if "toolConfig" in body:
                raise IncomparableRuns("Ambiguous native provider tool configuration")
            frames = body.get("tools", [])
        if not isinstance(frames, list):
            raise IncomparableRuns("Native provider tool definitions must be an exact array")
        contracts, frame_metadata = {}, []
        for frame in frames:
            if protocol == "converse" and isinstance(frame, dict) and set(frame) == {"cachePoint"}:
                frame_metadata.append(frame)
                continue
            contract, extra = native_tool_contract(frame, protocol)
            if contract["name"] in contracts:
                raise IncomparableRuns("Ambiguous duplicate native provider function names")
            contracts[contract["name"]] = contract
            frame_metadata.append({"name": contract["name"], **extra})
        observations.append((protocol, contracts))
        receipts.append(
            {
                "call_id": call.get("call_id"),
                "protocol": protocol,
                "metadata_sha256": digest({"url": request["url"], "request": metadata, "tool_frames": frame_metadata}),
            }
        )
    if not observations:
        raise IncomparableRuns("Actual native provider-request tool definitions are missing or withheld")
    for name in names:
        source = catalog["tools"].get(name)
        seen = False
        for protocol, contracts in observations:
            actual = contracts.get(name)
            if actual is None:
                continue
            seen = True
            if source is None:
                raise IncomparableRuns(f"Actual provider function {name!r} is absent from the source catalog")
            expected_frame = tools_to_responses_format([source])[0] if protocol == "responses" else source
            expected, _ = native_tool_contract(expected_frame, "responses" if protocol == "responses" else "chat")
            if digest(actual) != digest(expected):
                raise IncomparableRuns(f"Actual provider definition does not establish source catalog tool {name!r}")
        if source is not None and not seen:
            raise IncomparableRuns(f"Actual provider definition evidence is missing for source catalog tool {name!r}")
    return receipts


def observe(raw: dict, catalog: dict, study: dict, load_trace: Callable[[str], dict], position: int) -> dict[str, Any]:
    scored = product_scoring_receipt(
        ProductRunReceipt.model_validate(raw), candidate_position=position, require_request_settings=True
    )
    scores = {score.position: score for score in scored.questions}
    by_scenario = {question["scenario_id"]: question for question in raw["questions"]}
    if len(by_scenario) != len(raw["questions"]):
        raise IncomparableRuns("Saved run scenario identities are ambiguous")
    rows, trace_hashes, policies, native_metadata = [], {}, {}, {}
    for item in study["predicate_sidecar"]:
        case = EvalDataset.model_validate(item)
        question = by_scenario.get(case.id)
        if question is None:
            raise IncomparableRuns("A selected probe is missing from the saved product run")
        expected = product_question(case)
        actual = EvaluationQuestionInput.model_validate({key: question[key] for key in expected})
        if actual.model_dump(mode="json") != expected:
            raise IncomparableRuns("Saved product questions differ from the predicate sidecar")
        score = scores[question["position"]]
        attempt = next(
            candidate for candidate in question["candidate_attempts"] if candidate["id"] == score.candidate_attempt_id
        )
        conversation = attempt.get("conversation_id")
        if not isinstance(conversation, str) or not conversation:
            raise IncomparableRuns("Selected product attempt has no owned conversation trace")
        evidence = load_trace(conversation)
        trace = evidence["trace"]
        if trace.get("conversation_id") != conversation:
            raise IncomparableRuns("The product API returned another conversation trace")
        names = set(study["changed_tools"]) & set().union(*(watched(turn) for turn in case.turns))
        native_metadata[case.id] = verify_definitions(trace, evidence["request_snapshots"], catalog, names)
        trace_hashes[case.id] = digest(evidence)
        curated = curated_judge_trace(trace, [], [turn.user_message for turn in case.turns])
        turns = defaultdict(list)
        current = None
        for event in curated["events"]:
            if event["kind"] == "user_message":
                current = event["turn"]
            if current is not None:
                turns[current].append(event)
        for index, turn in enumerate(case.turns, 1):
            evidence = {"events": turns[index]}
            if sum(event["kind"] == "final_response" for event in evidence["events"]) != 1:
                raise IncomparableRuns("Complete final response evidence is required for every study turn")
            arguments = tool_argument_failures(turn, evidence)
            for name in sorted(names & watched(turn)):
                constraint = QuestionTurn(
                    question=turn.user_message,
                    expected_answer=turn.reference_response,
                    required_tool_calls=[name] if name in turn.required_tool_calls else [],
                    forbidden_tool_calls=[name] if name in turn.forbidden_tool_calls else [],
                )
                selection = not tool_requirement_failures([constraint], evidence)
                if name in turn.required_tool_calls and name not in catalog["tools"]:
                    selection = False
                argument = name not in arguments if name in turn.required_tool_arguments else None
                rows.append(
                    {
                        "case_id": f"{case.id}:turn:{index}",
                        "tool": name,
                        "selection_pass": selection,
                        "arguments_pass": argument,
                        "contract_pass": selection and argument is not False,
                        "product_verdict": score.verdict,
                        "candidate_attempt_id": score.candidate_attempt_id,
                        "product_judge_attempt_id": score.judge_attempt_id,
                        "product_judge_contract_sha256": score.judge_contract_sha256,
                    }
                )
        request_digest = attempt.get("request_overrides_sha256")
        if request_digest is None:
            request_digest = request_overrides_digest(attempt["request_overrides"])
        policy = {
            "model_id": score.model_id,
            "reasoning": score.reasoning.model_dump(mode="json"),
            "request_overrides_sha256": request_digest,
        }
        policies[digest(policy)] = policy
    if len(policies) != 1:
        raise IncomparableRuns("Selected probes do not share one candidate model/reasoning/request policy")
    return {
        "run_id": raw["id"],
        "agent_id": raw["agent_configuration"]["agent_id"],
        "configuration_fingerprint": scored.configuration_fingerprint,
        "candidate_position": position,
        "policy_sha256": next(iter(policies)),
        "candidate_policy": next(iter(policies.values())),
        "native_request_metadata": native_metadata,
        "trace_sha256": trace_hashes,
        "rows": rows,
    }


def observe_retained(
    raw: dict, catalog: dict, study: dict, position: int, path: Path, client: ProductEvalClient | None = None
) -> dict:
    binding = {
        "api_origin": catalog["api_origin"],
        "catalog_sha256": digest(catalog),
        "study_sha256": digest(study),
        "run_sha256": digest(raw),
        "candidate_position": position,
    }
    retained = path.exists()
    traces = {}
    if retained:
        evidence = parse_object(path.read_bytes())
        if digest(evidence.get("binding")) != digest(binding) or not isinstance(evidence.get("traces"), dict):
            raise IncomparableRuns("Retained trace evidence belongs to another source-bound study or run")
        traces = evidence["traces"]

    def load_trace(conversation: str) -> dict:
        if conversation not in traces:
            if retained or client is None:
                raise IncomparableRuns("Retained trace evidence is incomplete")
            trace = client.request("GET", "../conversations/" + quote(conversation, safe="") + "/trace")
            traces[conversation] = {
                "trace": trace,
                "request_snapshots": load_request_snapshots(client, conversation, trace),
            }
        evidence = traces[conversation]
        if (
            not isinstance(evidence, dict)
            or set(evidence) != {"trace", "request_snapshots"}
            or not isinstance(evidence["trace"], dict)
            or not isinstance(evidence["request_snapshots"], dict)
        ):
            raise IncomparableRuns(
                "Retained trace evidence must contain exact product trace objects and their request snapshots"
            )
        return evidence

    result = observe(raw, catalog, study, load_trace, position)
    if not retained:
        experiment._write(path, {"binding": binding, "traces": traces})
    return result


def compare_observations(before: dict, after: dict, study: dict) -> dict[str, Any]:
    if (
        before["run_id"] == after["run_id"]
        or before["agent_id"] != after["agent_id"]
        or before["policy_sha256"] != after["policy_sha256"]
    ):
        raise IncomparableRuns("Use different saved runs of the same agent and candidate request policy")
    left = {(row["case_id"], row["tool"]): row for row in before["rows"]}
    right = {(row["case_id"], row["tool"]): row for row in after["rows"]}
    if not left or left.keys() != right.keys():
        raise IncomparableRuns("Tool study case coverage differs")
    regressions = [
        f"{case}:{tool}"
        for (case, tool), row in left.items()
        if row["contract_pass"] and not right[(case, tool)]["contract_pass"]
    ]
    metrics = {}
    for tool in study["changed_tools"]:
        metrics[tool] = {}
        for field in ["selection_pass", "arguments_pass", "contract_pass"]:
            old = [row[field] for row in before["rows"] if row["tool"] == tool and row[field] is not None]
            new = [row[field] for row in after["rows"] if row["tool"] == tool and row[field] is not None]
            metrics[tool][field] = {
                "samples": len(old),
                "baseline": sum(old) / len(old) if old else None,
                "candidate": sum(new) / len(new) if new else None,
                "delta": (sum(new) - sum(old)) / len(old) if old else None,
            }
    return {
        "status": "regression" if regressions else "no_regression",
        "evidence_kind": "product_tool_contract_study",
        "study_sha256": digest(study),
        "baseline_source": study["baseline_source"],
        "candidate_source": study["candidate_source"],
        "baseline_catalog_sha256": study["baseline_catalog_sha256"],
        "candidate_catalog_sha256": study["candidate_catalog_sha256"],
        "baseline": before,
        "candidate": after,
        "per_tool": metrics,
        "regressions": regressions,
        "comparison_scope": (
            "Tool-contract observations retain differing configuration fingerprints; "
            "this is not a same-configuration product-judge comparison"
        ),
    }


def verify_question_sets(client: ProductEvalClient, body: dict, study: dict, before: dict) -> None:
    ids = body.get("question_set_ids")
    if (
        not isinstance(ids, list)
        or not ids
        or any(not isinstance(id, str) or not id for id in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError("Use exact unique saved question-set IDs")
    environments = client.request("GET", "environments")
    environment_by_name = {environment["name"]: environment for environment in environments["environments"]}
    for item in study["predicate_sidecar"]:
        case = EvalDataset.model_validate(item)
        environment = environment_by_name.get(case.eval_environment)
        required = set().union(*(set(turn.required_tool_calls) for turn in case.turns))
        if environment is None or environment["live_tools"] != [] or not required <= set(environment["mocked_tools"]):
            raise IncomparableRuns(
                "Selected studies require registered mock-only environments covering every expected tool"
            )
    expected = {question["scenario_id"]: question for question in study["question_set_request"]["questions"]}
    actual = []
    for id in ids:
        saved = client.request("GET", "question-sets/" + quote(id, safe=""))
        if saved.get("id") != id:
            raise IncomparableRuns("The API returned another saved question set")
        actual.extend(
            EvaluationQuestionInput.model_validate(question).model_dump(mode="json") for question in saved["questions"]
        )
    if len(actual) != len(expected) or {question["scenario_id"]: question for question in actual} != expected:
        raise IncomparableRuns("Saved question sets must contain exactly the selected reviewed study questions")
    cap = body.get("max_cost_usd")
    if not isinstance(cap, str) or not re.fullmatch(r"(0|[1-9][0-9]{0,6})(\.[0-9]{1,8})?", cap) or Decimal(cap) <= 0:
        raise ValueError("A positive explicit product max_cost_usd is required")
    if body.get("source_run_id") is not None or body.get("agent_id") != before["agent_id"]:
        raise IncomparableRuns("Start a current-configuration run of the baseline agent, not a frozen source replay")
    candidates = body.get("candidates")
    if not isinstance(candidates, list) or len(candidates) != 1:
        raise IncomparableRuns("A tool study admits one explicit candidate model/reasoning policy")
    from agentflow_core.llm.reasoning import ReasoningConfig

    policy = before["candidate_policy"]
    if (
        candidates[0].get("model_id") != policy["model_id"]
        or ReasoningConfig.model_validate(candidates[0].get("reasoning")).model_dump(mode="json") != policy["reasoning"]
        or policy["request_overrides_sha256"] != request_overrides_digest(None)
    ):
        raise IncomparableRuns(
            "The admitted candidate must retain the baseline model, reasoning and default request settings"
        )


def run(args, *, before_client: ProductEvalClient, after_client: ProductEvalClient) -> tuple[dict, int]:
    before_catalog, after_catalog = read_catalog(args.baseline_catalog), read_catalog(args.candidate_catalog)
    if before_catalog["api_origin"] != args.baseline_origin or after_catalog["api_origin"] != args.candidate_origin:
        raise IncomparableRuns("Catalogs must name the explicitly selected baseline and candidate API origins")
    study = plan(before_catalog, after_catalog, args.dataset_file)
    if not study["changed_tools"]:
        return {"status": "not_required", "study_sha256": digest(study), "changed_tools": []}, 0
    sidecar = args.output.with_suffix(".study.json")
    operation_exists = args.output.with_suffix(".operation.json").exists()
    retained_execution = operation_exists or args.output.with_suffix(".candidate.json").exists()
    if retained_execution and not sidecar.exists():
        raise IncomparableRuns("Study recovery requires its original predicate sidecar")
    if sidecar.exists() and digest(parse_object(sidecar.read_bytes())) != digest(study):
        raise IncomparableRuns("This output belongs to another source catalog or predicate sidecar")
    baseline_raw = args.baseline.read_bytes()
    baseline_hash = hashlib.sha256(baseline_raw).hexdigest()
    baseline_envelope = parse_object(baseline_raw)
    if baseline_envelope.get("api_origin") != args.baseline_origin:
        raise IncomparableRuns("The retained baseline receipt belongs to another API origin")
    before = observe_retained(
        baseline_envelope["run"],
        before_catalog,
        study,
        args.baseline_position,
        args.output.with_suffix(".baseline-traces.json"),
        before_client,
    )
    delivery_args = [
        "--base-url",
        args.candidate_origin,
        "--baseline",
        str(args.baseline),
        "--output",
        str(args.output),
        "--baseline-position",
        str(args.baseline_position),
        "--candidate-position",
        str(args.candidate_position),
        "--poll-seconds",
        str(args.poll_seconds),
        "--timeout-seconds",
        str(args.timeout_seconds),
    ]
    request_hash = None
    if args.request_file:
        request_raw = args.request_file.read_bytes()
        request_hash = hashlib.sha256(request_raw).hexdigest()
        if args.candidate_position != 0:
            raise ValueError("A new single-candidate study uses candidate position0")
        if not operation_exists:
            verify_question_sets(after_client, parse_object(request_raw), study, before)
        delivery_args.extend(["--request-file", str(args.request_file), "--idempotency-key", args.idempotency_key])
        if args.confirm_model_calls:
            delivery_args.append("--confirm-model-calls")
    else:
        delivery_args.extend(["--candidate-run-id", args.candidate_run_id])
    delivery = experiment.parse_args(delivery_args)
    experiment._write(sidecar, study)

    def compare(_baseline, _candidate, *, baseline_position, candidate_position):
        if _baseline.id != before["run_id"] or baseline_position != before["candidate_position"]:
            raise IncomparableRuns("The delivered baseline differs from its observed study provenance")
        envelope = parse_object(args.output.with_suffix(".candidate.json").read_bytes())
        after = observe_retained(
            envelope["run"],
            after_catalog,
            study,
            candidate_position,
            args.output.with_suffix(".candidate-traces.json"),
            after_client,
        )
        return compare_observations(before, after, study)

    return experiment.run(
        delivery,
        client=after_client,
        comparison=compare,
        expected_baseline_sha256=baseline_hash,
        expected_request_sha256=request_hash,
    )


def compare_archives(args) -> tuple[dict, int]:
    before_catalog, after_catalog = read_catalog(args.baseline_catalog), read_catalog(args.candidate_catalog)
    if before_catalog["api_origin"] != args.baseline_origin or after_catalog["api_origin"] != args.candidate_origin:
        raise IncomparableRuns("Catalogs must name the selected API origins")
    study = plan(before_catalog, after_catalog, args.dataset_file)
    if not study["changed_tools"]:
        return {"status": "not_required", "changed_tools": [], "study_sha256": digest(study)}, 0
    observations, receipt_hashes = [], []
    for receipt, evidence, catalog, position in (
        (args.baseline, args.baseline_traces, before_catalog, args.baseline_position),
        (args.candidate_receipt, args.candidate_traces, after_catalog, args.candidate_position),
    ):
        envelope = parse_object(receipt.read_bytes())
        _, receipt_hash = read_product_receipt(receipt)
        receipt_hashes.append(receipt_hash)
        if envelope.get("api_origin") != catalog["api_origin"]:
            raise IncomparableRuns("Receipt and source catalog API origins differ")
        observations.append(observe_retained(envelope["run"], catalog, study, position, evidence))
    result = compare_observations(observations[0], observations[1], study)
    result.update(baseline_receipt_sha256=receipt_hashes[0], candidate_receipt_sha256=receipt_hashes[1])
    return result, int(result["status"] == "regression")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    snapshot = commands.add_parser(
        "capture", help="Capture bundled model-facing contracts and source-file digests offline"
    )
    snapshot.add_argument("--api-origin", required=True)
    snapshot.add_argument("--output", type=Path, required=True)
    planned = commands.add_parser("plan", help="Select reviewed probes only for changed descriptions or schemas")
    execution = commands.add_parser(
        "run", help="Read or explicitly admit canonical product work; never another runner/judge"
    )
    archived = commands.add_parser("compare", help="Recompute retained product tool evidence offline")
    for command in (planned, execution, archived):
        command.add_argument("--baseline-catalog", type=Path, required=True)
        command.add_argument("--candidate-catalog", type=Path, required=True)
        command.add_argument("--dataset-file", type=Path, required=True)
        command.add_argument("--output", type=Path, required=True)
    for command in (execution, archived):
        command.add_argument("--baseline-origin", required=True)
        command.add_argument("--candidate-origin", required=True)
        command.add_argument("--baseline", type=Path, required=True)
        command.add_argument("--baseline-position", type=int, default=0)
        command.add_argument("--candidate-position", type=int, default=0)
    archived.add_argument("--candidate-receipt", type=Path, required=True)
    archived.add_argument("--baseline-traces", type=Path, required=True)
    archived.add_argument("--candidate-traces", type=Path, required=True)
    selection = execution.add_mutually_exclusive_group(required=True)
    selection.add_argument("--request-file", type=Path)
    selection.add_argument("--candidate-run-id")
    execution.add_argument("--idempotency-key")
    execution.add_argument("--confirm-model-calls", action="store_true")
    execution.add_argument("--poll-seconds", type=float, default=2)
    execution.add_argument("--timeout-seconds", type=float, default=300)
    args = parser.parse_args(argv)
    if args.action in {"run", "compare"}:
        if min(args.baseline_position, args.candidate_position) < 0:
            parser.error("Candidate positions must be nonnegative")
        if args.action == "run" and args.request_file and (not args.confirm_model_calls or not args.idempotency_key):
            parser.error("Queuing requires --confirm-model-calls and an exact idempotency key")
    return args


def main() -> int:
    args = parse_args()
    try:
        if args.action == "capture":
            result, code = capture(args.api_origin), 0
        elif args.action == "plan":
            result, code = (
                plan(read_catalog(args.baseline_catalog), read_catalog(args.candidate_catalog), args.dataset_file),
                0,
            )
        elif args.action == "compare":
            result, code = compare_archives(args)
        else:
            before_client = ProductEvalClient(args.baseline_origin, os.environ.get("AGENTFLOW_BASELINE_TOKEN", ""))
            try:
                after_client = ProductEvalClient(args.candidate_origin, os.environ.get("AGENTFLOW_TOKEN", ""))
                try:
                    result, code = run(args, before_client=before_client, after_client=after_client)
                finally:
                    after_client.close()
            finally:
                before_client.close()
        experiment._write(args.output, result)
    except (IncomparableRuns, ValueError, KeyError, OSError, httpx.HTTPError) as exc:
        result, code = {"status": "incomparable_or_invalid", "error_type": type(exc).__name__}, 2
    print(json.dumps(result, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
