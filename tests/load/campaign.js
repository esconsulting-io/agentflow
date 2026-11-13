// One global arrival stream, with authenticated tenant/actor credentials per iteration.
import http from "k6/http";
import { check } from "k6";
import exec from "k6/execution";
import { Counter, Rate, Trend } from "k6/metrics";
import { scenario, summaryTrendStats } from "./lib.js";
import { parseEvents, turnOutcome } from "./chat_events.js";
import { FAILURE_REASONS, failureReason } from "./campaign_diagnostics.js";

const PLAN = JSON.parse(open(__ENV.CAMPAIGN_PLAN));
const attempts = new Counter("campaign_attempts");
const actorAttempts = new Counter("campaign_actor_attempts");
const completed = new Rate("campaign_completed");
const rejected = new Counter("campaign_rejected");
const latency = new Trend("campaign_latency_ms", true);
const preparation = new Trend("campaign_prep_ms", true);
const firstToken = new Trend("campaign_first_token_ms", true);
const firstTokenSamples = new Counter("campaign_first_token_samples");
const runToFirstText = new Trend("campaign_run_to_first_text_ms", true);
const runToFirstTextSamples = new Counter("campaign_run_to_first_text_samples");
const failures = new Counter("campaign_failures");
let failureSamples = 0;

function recordFailure(response, tags, actor, requestId) {
  const reason = response ? failureReason(response) : "runner_error";
  failures.add(1, { ...tags, reason });
  // Per-VU bound also bounds the entire stage to 3 * configured max_vus records.
  if (failureSamples++ < 3) console.warn(JSON.stringify({
    event: "campaign_request_failed", tenant: tags.tenant, actor,
    request_id: requestId, status: response ? response.status : null, reason,
    response_correlated: Boolean(response && response.headers["X-Request-Id"] === requestId),
  }));
}

const thresholds = {};
for (const reason of FAILURE_REASONS) thresholds[`campaign_failures{reason:${reason}}`] = ["count>=0"];
for (const tenant of PLAN.tenants) {
  for (const actor of tenant.actors) {
    thresholds[`campaign_actor_attempts{tenant:${tenant.name},actor:${actor.name}}`] = ["count>=0"];
  }
  for (const reason of FAILURE_REASONS) {
    thresholds[`campaign_failures{tenant:${tenant.name},reason:${reason}}`] = ["count>=0"];
  }
  for (const name of ["campaign_attempts", "campaign_rejected", "campaign_first_token_samples", "campaign_run_to_first_text_samples"]) {
    thresholds[`${name}{tenant:${tenant.name}}`] = ["count>=0"];
  }
  thresholds[`campaign_completed{tenant:${tenant.name}}`] = ["rate>=0"];
  for (const name of ["campaign_latency_ms", "campaign_prep_ms", "campaign_first_token_ms", "campaign_run_to_first_text_ms"]) {
    thresholds[`${name}{tenant:${tenant.name}}`] = ["p(95)>=0"];
  }
  for (const operation of ["conversations", "conversation", "timeline", "chat.turn"]) {
    thresholds[`http_req_duration{tenant:${tenant.name},name:${operation}}`] = ["p(95)>=0"];
    thresholds[`http_reqs{tenant:${tenant.name},name:${operation}}`] = ["count>=0"];
  }
}

export const options = {
  scenarios: { campaign: Object.assign(scenario(PLAN.rate, PLAN.max_vus), { gracefulStop: "130s" }) },
  thresholds,
  summaryTrendStats,
};

export default function () {
  const index = exec.scenario.iterationInTest;
  const tenant = PLAN.tenants[index % PLAN.tenants.length];
  const turn = Math.floor(index / PLAN.tenants.length);
  const actor = tenant.actors[turn % tenant.actors.length];
  const requestId = `load_${PLAN.run_id}_${PLAN.stage_id}_${index}`;
  const headers = { "Content-Type": "application/json", Authorization: `Bearer ${actor.token}`, "x-agentflow-tenant": tenant.name,
    "X-Request-ID": requestId };
  const tags = { tenant: tenant.name };
  attempts.add(1, tags);
  actorAttempts.add(1, { ...tags, actor: actor.name });
  rejected.add(0, tags);
  firstTokenSamples.add(0, tags);
  runToFirstTextSamples.add(0, tags);
  let success = false;
  let response = null;
  try {
    if (PLAN.profile === "read_path") {
      // Advancing after a complete actor rotation covers every operation for each identity.
      const target = actor.targets[Math.floor(turn / tenant.actors.length) % actor.targets.length];
      response = http.get(`${PLAN.base_url}${target.path}`, { headers, tags: { ...tags, name: target.name }, timeout: "120s", redirects: 0 });
      latency.add(response.timings.duration, tags);
      success = response.status === 200;
      if (success) {
        const payload = response.json();
        if (target.name === "conversations") success = Array.isArray(payload.conversations) &&
          payload.conversations.some((item) => actor.fixture_ids.includes(item.id));
        if (target.name === "conversation") success = payload.id === target.path.split("/").pop();
        if (target.name === "timeline") success = payload.conversation.id === target.path.split("/")[4] && Array.isArray(payload.messages);
      }
      if (response.status === 503) rejected.add(1, tags);
    } else {
      if (index >= PLAN.conversations.length) throw new Error("Campaign exceeded its prepared work budget");
      response = http.post(`${PLAN.base_url}/api/v1/agents/${tenant.agent_id}/chat`, JSON.stringify({
        conversation_id: PLAN.conversations[index],
        message_id: `msg_${PLAN.stage_id}_${index}`,
        message: PLAN.prompt,
        model: PLAN.model,
        stream: true,
      }), { headers, tags: { ...tags, name: "chat.turn" }, timeout: "120s", redirects: 0 });
      latency.add(response.timings.duration, tags);
      const events = response.status === 200 ? parseEvents(response.body) : [];
      success = response.status === 200 && turnOutcome(events, PLAN.expected_answer) === "completed";
      if (response.status === 503) rejected.add(1, tags);
      const at = (event) => event ? Date.parse(event.timestamp) : NaN;
      const accepted = at(events.find((event) => event.type === "stream_accepted"));
      const started = at(events.find((event) => event.type === "stream_run_started"));
      const text = at(events.find((event) => event.type === "delta" && event.call_id && event.call_id === event.root_call_id &&
        typeof event.content === "string" && event.content.length > 0 && (event.metadata || {}).content_type !== "reasoning"));
      if (success && Number.isFinite(accepted) && Number.isFinite(text) && text >= accepted) {
        firstToken.add(text - accepted, tags);
        firstTokenSamples.add(1, tags);
      }
      if (Number.isFinite(accepted) && Number.isFinite(started) && started >= accepted) preparation.add(started - accepted, tags);
      if (success && Number.isFinite(started) && Number.isFinite(text) && text >= started) {
        runToFirstText.add(text - started, tags);
        runToFirstTextSamples.add(1, tags);
      }
    }
  } catch (_) {
    // Do not log request bodies, responses, or credentials. An unclassified request is still a failed attempt.
    success = false;
  }
  if (!success) recordFailure(response, tags, actor.name, requestId);
  completed.add(success, tags);
  check(success, { "campaign work succeeded": (value) => value }, tags);
}

export function handleSummary(data) {
  return { [__ENV.SUMMARY_PATH]: JSON.stringify(data) };
}
