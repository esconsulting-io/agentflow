// Chat load profile: an arrival rate of streamed chat turns, each a new
// conversation, spread over a pool of users. benchmarks/load/run.py supplies the
// environment and turns the summary into a result file.
//
// k6 buffers a streamed response until it ends, so the phases of a turn are
// read from the server timestamps on its events rather than from arrival time.
import http from "k6/http";
import { check } from "k6";
import exec from "k6/execution";
import { Rate, Trend } from "k6/metrics";
import { parseEvents, turnOutcome } from "./chat_events.js";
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
  const response = http.post(`${BASE_URL}/api/v1/agents/${PLAN.agent_id}/chat`, JSON.stringify(body), {
    headers: headers(userId),
    tags,
    timeout: "120s",
  });

  const events = response.status === 200 ? parseEvents(response.body) : [];
  const outcome = response.status === 200 ? turnOutcome(events, PLAN.expected_answer) : "failed";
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
