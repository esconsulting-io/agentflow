// Read-path load profile: a request rate spread evenly over the targets
// benchmarks/load/run.py resolved from the server's OpenAPI document. The runner
// supplies the environment and turns the summary into a result file.
import http from "k6/http";
import { check } from "k6";
import exec from "k6/execution";
import { BASE_URL, handleSummary, headers, reportPerOperation, scenario, summaryTrendStats } from "./lib.js";

const TARGETS = JSON.parse(open(__ENV.TARGETS_PATH));

export const options = {
  scenarios: { read_path: scenario(20, 50) },
  thresholds: reportPerOperation(TARGETS.map((target) => target.operation_id)),
  summaryTrendStats,
};

export default function () {
  const target = TARGETS[exec.scenario.iterationInTest % TARGETS.length];
  const tags = { name: target.operation_id };
  const response = http.get(`${BASE_URL}${target.url}`, { headers: headers(), tags });
  check(response, { "status is 200": (r) => r.status === 200 }, tags);
}

export { handleSummary };
