// Shared by the k6 profiles. benchmarks/load/run.py supplies the environment, reads the
// summary, and decides whether the run is acceptable; nothing here gates.
export const BASE_URL = __ENV.BASE_URL || "http://127.0.0.1:8000";

// Arrival rate, not a fixed pool of virtual users: iterations keep arriving on
// schedule when the server slows down, so queueing shows up in the numbers and
// iterations the server could not absorb are counted as dropped.
export function scenario(defaultRate, defaultMaxVUs) {
  const maxVUs = Number(__ENV.MAX_VUS || defaultMaxVUs);
  const shared = { timeUnit: "1s", preAllocatedVUs: maxVUs, maxVUs };
  if (__ENV.STAGES) {
    // Ramp, hold, ramp down: each stage moves to its target rate over its duration.
    return Object.assign(shared, { executor: "ramping-arrival-rate", startRate: 0, stages: JSON.parse(__ENV.STAGES) });
  }
  return Object.assign(shared, {
    executor: "constant-arrival-rate",
    rate: Number(__ENV.RATE || defaultRate),
    duration: __ENV.DURATION || "60s",
  });
}

// k6 only reports a tagged sub-metric when a threshold references it, so each
// operation gets always-true thresholds to surface its own numbers.
export function reportPerOperation(names) {
  const thresholds = {};
  for (const name of names) {
    thresholds[`http_req_duration{name:${name}}`] = ["p(95)>=0"];
    thresholds[`http_req_failed{name:${name}}`] = ["rate>=0"];
    thresholds[`checks{name:${name}}`] = ["rate>=0"];
  }
  return thresholds;
}

export function headers(userId) {
  const result = { "Content-Type": "application/json" };
  if (__ENV.AUTH_TOKEN) result.Authorization = `Bearer ${__ENV.AUTH_TOKEN}`;
  if (__ENV.TENANT) result["x-agentflow-tenant"] = __ENV.TENANT;
  if (userId || __ENV.USER_ID) result["x-agentflow-user-id"] = userId || __ENV.USER_ID;
  return result;
}

export const summaryTrendStats = ["med", "p(95)", "p(99)", "max"];

export function handleSummary(data) {
  return { [__ENV.SUMMARY_PATH || "summary.json"]: JSON.stringify(data) };
}
