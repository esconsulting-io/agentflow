import test from "node:test";
import assert from "node:assert/strict";
import { parseAgentLabTimelineResponse, parseAgentLabTraceResponse } from "../src/lib/responses/evaluations.ts";
import {
  canEditExperiment, evaluatedCandidate, experimentEvaluationPath, readEvaluationReference,
  recordedScope, seedFromSearch, setupCandidateIds, validateSetup, validExperimentId,
} from "../src/lib/experiments.ts";
import { savedLaneText } from "../src/lib/sdk-experiments-repository.ts";
import { parseExperimentSession, validateExperimentEvaluation, validationCandidateIds } from "../src/lib/experiment-evaluation-wire.ts";
import { responseTrace, responseTraceDebug } from "../src/lib/experiment-responses.ts";
import { experimentChatConversation } from "../src/lib/experiment-chat.ts";
import { projectRecordedConversation } from "../src/lib/live-chat-workspace-view.ts";

const available = { id: "active", agentId: "agent", parentId: null, name: "Active", available: true };

test("saved experiment turns keep activity with its own reply when earlier runs reused call identifiers", () => {
  const segments = ["First", "Second"].map(label => experimentChatConversation({
    name: label + " agent", content: label + " reply", feedback: "None", chat: [
      { id: label, callId: "root", kind: "assistant", status: "completed", text: label + " reply",
        timeline: [{ kind: "call", callId: "lookup" }, { kind: "text", text: label + " reply" }] },
      { id: "lookup", parentId: "root", kind: "tool", status: "completed", name: label + " lookup", text: label + " result" },
    ],
  }, { id: label + "-prompt", text: label + " prompt" }));
  const entries = projectRecordedConversation({ ...segments[0]!, entries: segments.flatMap(segment => segment.entries) }, {});
  const replies = entries.filter(entry => entry.kind === "main-agent-turn");
  assert.deepEqual(replies.map(entry => ({
    agent: entry.value.agent.name,
    tools: entry.timeline?.flatMap(row => row.kind === "activity-group" ? row.children ?? [] : [])
      .filter(row => row.kind === "tool-call-reader").map(row => row.value.activity.label),
  })), [{ agent: "First agent", tools: ["First lookup"] }, { agent: "Second agent", tools: ["Second lookup"] }]);
});

test("experiment setup validates active candidates, ordering limits, and permissible repetition", () => {
  const catalog = [available, { ...available, id: "retired", available: false }];
  const setup = { title: "  Comparison  ", candidateIds: ["active"], kind: "agents" as const };
  assert.equal(validateSetup(setup, catalog), "Comparison");
  assert.throws(() => validateSetup({ ...setup, candidateIds: ["retired"] }, catalog), /available candidate/);
  assert.throws(() => validateSetup({ ...setup, candidateIds: ["active", "active"] }, catalog));
  assert.equal(validateSetup({ ...setup, kind: "configurations", candidateIds: setupCandidateIds("configurations", "active") }, catalog), "Comparison");
  assert.equal(validateSetup({ ...setup, kind: "consistency", candidateIds: setupCandidateIds("consistency", "active") }, catalog), "Comparison");
  assert.throws(() => validateSetup({ ...setup, kind: "consistency", candidateIds: ["active"] }, catalog));
  assert.throws(() => validateSetup({ ...setup, title: "a".repeat(121) }, catalog));
});

test("session write access requires owner or editor plus a writable record", () => {
  assert.equal(canEditExperiment({ access: "editor", readOnly: false }), true);
  assert.equal(canEditExperiment({ access: "owner", readOnly: true }), false);
  assert.equal(canEditExperiment({ access: "viewer", readOnly: false }), false);
  assert.equal(canEditExperiment({ access: "unknown", readOnly: false }), false);
});

test("historical scope uses the recorded path, with explicit older-record states", () => {
  assert.equal(recordedScope({ status: "recorded", version: 1, path: [
    { provider: "standalone", scope_type: "product", scope_id: "A", display_name: "Product A" },
    { provider: "standalone", scope_type: "team", scope_id: "B", display_name: null },
  ] }), "Product A / team B");
  assert.equal(recordedScope({ status: "partition_only" }), "Scope path unavailable");
  assert.equal(recordedScope({ status: "unknown" }), "Scope not recorded");
});

test("evaluation links and reverse positional lookup require saved run and candidate identity", () => {
  const link = readEvaluationReference({ run_id: "eval-17", attempt_id: "try-1", candidate_ids: ["two", "one", "two"] })!;
  assert.equal(experimentEvaluationPath(link), "/lab/evals?run=eval-17&answer=try-1");
  assert.equal(readEvaluationReference({ attempt_id: "try-1" }), undefined);
  assert.equal(evaluatedCandidate("?evaluation_run_id=eval-17&candidate_position=1", [link]), "one");
  assert.equal(evaluatedCandidate("?evaluation_run_id=unrelated&candidate_position=1", [link]), undefined);
  assert.equal(evaluatedCandidate("?evaluation_run_id=eval-17&candidate_position=03", [link]), undefined);
});

test("seed navigation rejects partial or non-route identities", () => {
  assert.equal(seedFromSearch("?source_agent_id=first"), null);
  assert.equal(validExperimentId("../other"), false);
  assert.equal(validExperimentId("part%2Fother"), false);
  assert.deepEqual(seedFromSearch("?source_conversation_id=source&source_assistant_part_id=reply&source_user_part_id=prompt&source_agent_id=agent"),
    { source_conversation_id: "source", source_assistant_part_id: "reply", source_user_part_id: "prompt", source_agent_id: "agent" });
});

test("saved lane answer stays within its own request window and rejects an unrelated response link", () => {
  const messages = [
    { role: "user", id: "first" },
    { role: "assistant", id: "wrong-answer", content: "Wrong parent.", request_user_part_id: "second" },
    { role: "user", id: "second" },
    { role: "assistant", id: "second-answer", content: "Second answer.", request_user_part_id: "second" },
    { role: "user", id: "third" },
    { role: "assistant", id: "third-answer", content: "Third answer." },
  ];
  assert.equal(savedLaneText(messages, "first"), undefined);
  assert.equal(savedLaneText(messages, "second"), "Second answer.");
  assert.equal(savedLaneText(messages, "third"), "Third answer.");
});

test("response-wire validation binds proposed configurations to the preserved original agent and first turn", () => {
  const stamp = "2026-11-20T17:00:00Z";
  const raw = {
    id: "lab", title: "Evaluation follow-up", created_at: stamp, updated_at: stamp,
    evaluation_source: { run_id: "source", attempt_id: "answer", question_id:"question",turns:[],eval_environment:null,judge_model_id:"judge",judge_reasoning:{mode:"omitted"},judge_max_tokens:1000,runtime_overrides:{},verdict:null },
    source_seed: { source_conversation_id: "chat", source_assistant_part_id: "answer", source_user_part_id: "prompt", source_agent_id: "agent" },
    candidates: ["original", "variant", "unrelated", "later"].map(id => ({
      id, agent_id: id === "unrelated" ? "wrong-agent" : "agent", kind: "agent", name: id, display_name: id,
      tool_count: 0, is_available: true, conversation_id: `lane-${id}`,
    })),
    messages: [
      { id: "baseline", prompt: "Preserved question", created_at: stamp, responses: ["original", "variant", "unrelated"].map(id => ({
        candidate_id: id, message_id: `request-${id}`, status: "completed", observed: id === "original",
      })) },
      { id: "second", prompt: "Another question", created_at: stamp, responses: [{ candidate_id: "later", message_id: "request-later" }] },
    ],
  };
  const session = parseExperimentSession(raw);
  assert.equal(session.responseWire, true);
  assert.equal(session.messages[0].lanes[1].conversation_id, "lane-variant");
  assert.deepEqual(validationCandidateIds(session), ["variant"]);
  assert.deepEqual(validationCandidateIds({ ...session, source_seed: null }), []);
  assert.throws(() => parseExperimentSession({ ...raw, candidates: [...raw.candidates, raw.candidates[0]] }), /could not be verified/);
  assert.throws(() => parseExperimentSession({ ...raw, candidates: raw.candidates.slice(0, 2) }), /could not be verified/);
});

test("evaluation acknowledgements must echo the authorized session, source and candidate order", () => {
  const draft = { candidateIds: ["second", "first"], scope: "attempt" as const, maximumCost: "1.50" };
  const source = { run: "original-run", attempt: "answer" };
  const provenance = {
    session_id: "lab", run_id: source.run, attempt_id: source.attempt, scope: draft.scope, candidate_ids: draft.candidateIds,
  };
  const result = { id: "queued-run", source_evaluation: provenance };
  assert.deepEqual(validateExperimentEvaluation(draft, "lab", source, result), { run: "queued-run", candidateIds: draft.candidateIds });
  for (const mismatch of [{ session_id: "other" }, { run_id: "other" }, { attempt_id: "other" },
    { scope: "question_set" }, { candidate_ids: ["first", "second"] }]) {
    assert.throws(() => validateExperimentEvaluation(draft, "lab", source, {
      ...result, source_evaluation: { ...provenance, ...mismatch },
    }), /could not be verified/);
  }
});

test("trace events and debug call usage are limited to the recorded answer root", () => {
  const event = (id: string, root: string, type: string, milliseconds: number, seq: number) => ({
    type, call_id: id, root_call_id: root, parent_call_id: id === root ? null : root,
    call_type: "tool", call_name: id, seq, timestamp: new Date(1760000000000 + milliseconds).toISOString(), metadata: {},
  });
  const { messages: [assistant] } = parseAgentLabTimelineResponse({
    conversation: { id: "lane", origin_type: "agent_lab",creation_scope:{status:"unknown"},latest_run_status:null,owner_principal:null },
    messages: [{ type: "message", id: "answer", seq: 2, role: "assistant", content: "Stored reply", metadata: { root_call_id: "root" },
      unifiedEvents: [event("foreign", "another-root", "start", 0, 1), event("root", "root", "start", 100, 2),
        event("lookup", "root", "start", 115, 3), event("lookup", "root", "end", 145, 4)] }],
  });
  const projection = responseTrace(assistant, "Recorded scope");
  assert.deepEqual(projection.steps.map(step => [step.id, step.offsetMs, step.durationMs]), [["root", 0, null], ["lookup", 15, 30]]);
  assert.equal(projection.durationMs, 45);
  assert.deepEqual(responseTrace({ ...assistant, metadata: {} as typeof assistant.metadata }, "Recorded scope").steps, []);
  const trace = parseAgentLabTraceResponse({
    conversation_id: "lane", source: "llm_usage_events+llm_request_snapshots+conversation_parts",
    call_count: 2, calls: [{ call_id: "lookup" }, { call_id: "foreign" }],
  });
  assert.deepEqual(responseTraceDebug(trace, assistant).map(call => call.callId), ["lookup"]);
});
