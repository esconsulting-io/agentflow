// Write-path load profile: an arrival rate of create/read/update/delete cycles
// from cycles.json, one object type per iteration. benchmarks/load/run.py supplies
// the environment and turns the summary into a result file. The templating and
// the `expect` comparison mirror benchmarks/load/cycles.py.
import http from "k6/http";
import { check } from "k6";
import exec from "k6/execution";
import { BASE_URL, handleSummary, headers, reportPerOperation, scenario, summaryTrendStats } from "./lib.js";

const PLAN = JSON.parse(open(__ENV.CYCLES_PATH));
const PLACEHOLDER = /{(\w+)}/g;
const WHOLE_PLACEHOLDER = /^{(\w+)}$/;

const steps = [];
for (const cycle of PLAN.cycles) {
  for (const step of cycle.steps) steps.push(`${cycle.name}.${step.name}`);
}

export const options = {
  scenarios: { write_path: scenario(2, 50) },
  thresholds: reportPerOperation(steps),
  summaryTrendStats,
};

function render(template, variables) {
  if (Array.isArray(template)) return template.map((value) => render(value, variables));
  if (template !== null && typeof template === "object") {
    const result = {};
    for (const key of Object.keys(template)) result[key] = render(template[key], variables);
    return result;
  }
  if (typeof template !== "string") return template;
  const whole = template.match(WHOLE_PLACEHOLDER);
  if (whole) return variables[whole[1]];
  return template.replace(PLACEHOLDER, (_, name) => String(variables[name]));
}

function extract(payload, dottedPath) {
  return dottedPath.split(".").reduce((value, key) => value[key], payload);
}

function matches(step, response, variables) {
  if (!step.expect) return true;
  try {
    const payload = response.json();
    return Object.keys(step.expect).every(
      (path) => JSON.stringify(extract(payload, path)) === JSON.stringify(render(step.expect[path], variables)),
    );
  } catch (_) {
    return false;
  }
}

export default function () {
  const iteration = exec.scenario.iterationInTest;
  const cycle = PLAN.cycles[iteration % PLAN.cycles.length];
  const variables = Object.assign({}, PLAN.fixtures, { unique: `${PLAN.run_id}k${iteration}` });

  for (const step of cycle.steps) {
    let url = `${BASE_URL}${render(step.path, variables)}`;
    if (step.query) {
      const query = render(step.query, variables);
      url += `?${Object.keys(query)
        .map((key) => `${encodeURIComponent(key)}=${encodeURIComponent(query[key])}`)
        .join("&")}`;
    }
    const body = step.body === undefined ? null : JSON.stringify(render(step.body, variables));
    const tags = { name: `${cycle.name}.${step.name}` };
    const response = http.request(step.method, url, body, { headers: headers(), tags });
    const succeeded = check(
      response,
      {
        "status is 2xx": (r) => r.status >= 200 && r.status < 300,
        "response is the expected object": (r) => r.status >= 300 || matches(step, r, variables),
      },
      tags,
    );
    // Later steps depend on what this one created, so a failed step ends the cycle.
    if (!succeeded) return;
    for (const name of Object.keys(step.capture || {})) {
      variables[name] = extract(response.json(), step.capture[name]);
    }
  }
}

export { handleSummary };
