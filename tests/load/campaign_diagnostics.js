// Only known error discriminators leave the response boundary. Never persist response text.
const SERVER_CODES = [
  "database_busy", "request_coordination_unavailable",
  "scope_directory_loading", "tenant_bootstrap_deferred", "prompt_config_unavailable",
  "service_unavailable", "rate_limited",
];
export const FAILURE_REASONS = [
  "streaming_capacity", ...SERVER_CODES, "transport_error", "http_error", "unexpected_result", "runner_error",
];

export function failureReason(response) {
  if (response.status === 0) return "transport_error";
  if (response.status === 200) return "unexpected_result";
  try {
    const body = response.json();
    if (response.status === 503 && body.detail === "Server at streaming capacity") return "streaming_capacity";
    if (SERVER_CODES.includes(body.code)) return body.code;
  } catch (_) {
    // Proxies and non-JSON errors still have a bounded classification.
  }
  return response.status === 429 ? "rate_limited" : "http_error";
}
