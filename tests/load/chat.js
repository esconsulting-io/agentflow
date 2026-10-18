// Chat load profile: an arrival rate of streamed chat turns, each a new
// conversation, spread over a pool of users. tests/load/run.py supplies the
// environment and turns the summary into a result file.
//
// k6 buffers a streamed response until it ends, so the phases of a turn are
// read from the server timestamps on its events rather than from arrival time.
import http from "k6/http";
import { check } from "k6";
import exec from "k6/execution";
import { Rate, Trend } from "k6/metrics";
import { BASE_URL, handleSummary, headers, reportPerOperation, scenario, summaryTrendStats } from "./lib.js";

const PLAN = JSON.parse(open(__ENV.CHAT_PATH));
const TURN = "chat.turn";

// Accepted to run started: AgentFlow's preparation before the model is called.
const preparation = new Trend("chat_prep_ms", true);
// Accepted to first reply text: preparation plus the provider's time to first token.
const firstToken = new Trend("chat_first_token_ms", true);
// Run started to first reply text: what the provider (or its stand-in) contributed.
const providerFirstToken = new Trend("chat_provider_first_token_ms", true);
const completed = new Rate("chat_completed");
// 503 from streaming or database admission: the server shed the turn instead of queueing it.
const rejected = new Rate("chat_rejected");
const cancelled = new Rate("chat_cancelled");
const wrongAnswer = new Rate("chat_wrong_answer");

export const options = {
  scenarios: { chat: scenario(2, 200) },
  thresholds: reportPerOperation([TURN]),
  summaryTrendStats,
};

function parseEvents(body) {
  const events = [];
  for (const line of (body || "").split("\n")) {
    if (line.startsWith("data: {")) events.push(JSON.parse(line.slice(6)));
  }
  return events;
}

// Mirrors turn_outcome in tests/load/chat_events.py. An `end` event alone is not
// success: a cancelled turn emits one too.
function turnOutcome(events) {
  const root = events.filter((event) => event.call_id && event.call_id === event.root_call_id);
  if (root.some((event) => event.type === "run_cancelled")) return "cancelled";
  if (root.some((event) => event.type === "error")) return "failed";
  const end = root.find((event) => event.type === "end");
  if (!end) return "incomplete";
  const metadata = end.metadata || {};
  const content = end.content || {};
  const result = content.result;
  const cancelledResult = result !== null && typeof result === "object" && result.cancelled;
  if (metadata.execution_status === "cancelled" || cancelledResult) return "cancelled";
  if (metadata.terminal_outcome != null || content.success !== true) return "failed";
  if (typeof result !== "string") return "failed";
  if (PLAN.expected_answer !== null && result.trim() !== PLAN.expected_answer.trim()) return "wrong_answer";
  return "completed";
}

export default function () {
  const iteration = exec.scenario.iterationInTest;
  // Streams are capped per user, so one identity would measure the cap, not the server.
  const userId = PLAN.users > 0 ? `loadtest|user-${iteration % PLAN.users}` : null;
  const body = {
    message: "ping",
    message_id: `msg_${PLAN.run_id}k${iteration}`,
    stream: true,
  };
  if (PLAN.model) body.model = PLAN.model;
  const tags = { name: TURN };
  const response = http.post(`${BASE_URL}/api/v1/agent/${PLAN.agent_id}/chat`, JSON.stringify(body), {
    headers: headers(userId),
    tags,
    timeout: "120s",
  });

  const events = response.status === 200 ? parseEvents(response.body) : [];
  const outcome = response.status === 200 ? turnOutcome(events) : "failed";
  const isRoot = (event) => event.call_id === event.root_call_id;
  const at = (event) => (event ? Date.parse(event.timestamp) : null);
  const accepted = at(events.find((event) => event.type === "stream_accepted"));
  const started = at(events.find((event) => event.type === "stream_run_started"));
  const firstText = at(
    events.find(
      (event) =>
        event.type === "delta" &&
        isRoot(event) &&
        typeof event.content === "string" &&
        (event.metadata || {}).content_type !== "reasoning",
    ),
  );

  rejected.add(response.status === 503);
  completed.add(outcome === "completed");
  cancelled.add(outcome === "cancelled");
  wrongAnswer.add(outcome === "wrong_answer");
  check(response, { "turn completed with the expected answer": () => outcome === "completed" }, tags);
  if (accepted !== null && started !== null) preparation.add(started - accepted);
  if (accepted !== null && firstText !== null) firstToken.add(firstText - accepted);
  if (started !== null && firstText !== null) providerFirstToken.add(firstText - started);
}

export { handleSummary };
