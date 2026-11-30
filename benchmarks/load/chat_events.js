// Shared terminal-outcome contract for the legacy profile and tenant campaigns.
export function parseEvents(body) {
  return (body || "").split("\n").filter((line) => line.startsWith("data: {")).map((line) => JSON.parse(line.slice(6)));
}

export function turnOutcome(events, expectedAnswer) {
  const root = events.filter((event) => event.call_id && event.call_id === event.root_call_id);
  if (root.some((event) => event.type === "run_cancelled")) return "cancelled";
  if (root.some((event) => event.type === "error")) return "failed";
  const end = root.find((event) => event.type === "end");
  if (!end) return "incomplete";
  const metadata = end.metadata || {};
  const content = end.content || {};
  const result = content.result;
  if (metadata.execution_status === "cancelled" || (result && typeof result === "object" && result.cancelled)) return "cancelled";
  if (metadata.terminal_outcome != null || content.success !== true || typeof result !== "string" || !result.trim()) return "failed";
  if (expectedAnswer !== null && result.trim() !== expectedAnswer.trim()) return "wrong_answer";
  return "completed";
}
