import type { Attempt, Metric, QuestionSet, Run, Turn } from "../../../lib/evaluations/contracts";

import { projectSavedConversationTimeline } from "../../../lib/sdk-chat-repository.ts";

export function answerContent(answer = "") {
  if (!answer.includes("<artifact-marker")) return { text: answer, artifacts: [] };
  const [entry] = projectSavedConversationTimeline([{ id: "answer", role: "assistant", content: answer }], "", false);
  return { text: entry?.text ?? answer, artifacts: entry?.artifacts ?? [] };
}

export const judgedAccuracyDefinition = "Judged accuracy is the share of scored attempts that passed.";
export const taskSuccessDefinition = "Task success is the share of all planned attempts that passed.";

export function unrecordedAnswerLabel(status: Attempt["status"]) {
  return status === "pending" || status === "running" ? "Waiting for the candidate answer." : "No answer was recorded.";
}

export const readable = (value: string) => value.replace(/(^|[_-])(\w)/g, (_, gap: string, char: string) => (gap ? " " : "") + (gap ? char : char.toUpperCase()));
export function candidateNameWithoutReasoning(label: string, reasoning?: string) {
  const suffix = ` · ${reasoning}`;
  return reasoning && label.endsWith(suffix) ? label.slice(0, -suffix.length) : label;
}
export function candidateIdentity(label: string, effort?: string) {
  const suffix = effort ? ` · ${effort}` : "";
  const hasEffort = Boolean(suffix && label.toLowerCase().endsWith(suffix.toLowerCase()));
  return {
    name: hasEffort ? label : label + suffix,
    modelLabel: hasEffort ? label.slice(0, -suffix.length) : label,
    effort,
  };
}
export function percent(metric: Metric | undefined) {
  if (!metric || metric.value === null) return null;
  return metric.unit === "ratio" ? metric.value * 100 : metric.value;
}
export function metricLabel(metric?: Metric) {
  if (!metric || metric.value === null) return "Unavailable";
  const { value, unit, status } = metric;
  const label = unit.startsWith("usd") ? value.toLocaleString("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 6 }) :
    unit.startsWith("seconds") ? `${value.toLocaleString(undefined, { maximumFractionDigits: 2 })} s` :
    ["ratio", "percent"].includes(unit) ? `${percent(metric)!.toLocaleString(undefined, { maximumFractionDigits: 1 })}%` :
    value.toLocaleString();
  return status === "partial" ? `${label} (partial)` : label;
}

const usd = (maximumFractionDigits: number) => new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits });
export function formatUsd(value: number | null | undefined) {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—";
  if (value !== 0 && Math.abs(value) < 0.01) {
    return new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumSignificantDigits: 2 }).format(value);
  }
  return usd(2).format(value);
}
export function formatSeconds(value: number | null | undefined) {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—";
  if (value >= 3600) return `${Math.floor(value / 3600)} h ${Math.round(value % 3600 / 60)} min`;
  if (value >= 90) return `${Math.round(value / 60)} min`;
  return `${value.toLocaleString(undefined, { maximumFractionDigits: value < 10 ? 1 : 0 })} s`;
}
export function formatDuration(value: number | null | undefined) {
  if (value === null || value === undefined || !Number.isFinite(value) || value < 0) return "—";
  const seconds = Math.round(value);
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  if (seconds < 172800) return `${Math.floor(seconds / 3600)}h ${Math.floor(seconds % 3600 / 60)}m`;
  return `${Math.floor(seconds / 86400)}d ${Math.floor(seconds % 86400 / 3600)}h`;
}
export function formatRemaining(value: number) {
  if (value < 60) return "Under 1 min";
  if (value < 3600) return `~${Math.round(value / 60)} min`;
  return `~${Math.floor(value / 3600)}h ${Math.round(value % 3600 / 60)}m`;
}
export function formatBudgetUsd(value: number) {
  return new Intl.NumberFormat(undefined, { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(value);
}
export function partialCost(cost: Metric) {
  if (cost.status !== "partial" && cost.status !== "incomplete") return null;
  const { covered_attempts: covered, total_attempts: total } = cost;
  const coverage = covered !== undefined && total ? `${covered} of ${total} settled` : "Incomplete";
  return cost.value === null ? coverage : `${formatBudgetUsd(cost.value)} (${coverage})`;
}
export function formatCount(value: number | null | undefined, digits = 0) {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—";
  return value.toLocaleString(undefined, { maximumFractionDigits: digits });
}
export function formatRatio(value: number | null | undefined, digits = 1) {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—";
  return `${(value * 100).toLocaleString(undefined, { maximumFractionDigits: digits })}%`;
}
export const outcomeLabels = { pass: "Passed", fail: "Failed", error: "Error", unjudged: "Not judged", pending: "Pending", running: "Running" } as const;
export const outcomeOrder = ["pass", "fail", "error", "unjudged", "running"] as const;

export function displayLabel(value: string) {
  const text = value.replaceAll("_", " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}
export function evaluationTitle(name: string) {
  if (name.includes("_")) name = displayLabel(name);
  const [title, ...context] = name.split(" · ");
  return context.length ? `${title} (${context.join(", ")})` : name;
}

export function setTitle(set: QuestionSet, name = set.name) {
  const split = set.questions[0]?.turns[0]?.review_split;
  const prefix = `Judge ${split} · `;
  return evaluationTitle(split && name.startsWith(prefix) ? name.slice(prefix.length) : name);
}

export function setPurpose(set: QuestionSet) {
  const turn = set.questions[0]?.turns[0];
  if (!turn?.reviewed_turn_count) return turn?.review_split === "holdout" ? "Agent validation" : "Agent";
  return turn.review_split === "holdout" ? "Judge validation" : "Judge improvement";
}

interface ReviewedTurn { question: string; expected_answer: string; candidate_answer: string }

export function reviewedTurns(turn: Turn): ReviewedTurn[] {
  if (!turn.reviewed_turn_count) return [];
  const body = turn.question.split("\n## Turns\n")[1]?.split("\n")[0];
  if (!body) return [];
  try {
    const turns = JSON.parse(body);
    return Array.isArray(turns) && turns.length === turn.reviewed_turn_count &&
      turns.every(t => typeof t?.question === "string" && typeof t.candidate_answer === "string" && typeof t.expected_answer === "string") ? turns : [];
  } catch { return []; }
}

export function questionTitle(question: Run["questions"][number]) {
  return `Question ${(question.question_position ?? question.position) + 1}`;
}

export function questionLabel(turn?: Turn) {
  if (!turn) return "Saved question";
  return reviewedTurns(turn)[0]?.question ?? turn.question;
}

export function answerLabel(turn: Turn | undefined, answer?: string | null) {
  if (!turn?.reviewed_turn_count || !answer) return answer;
  try {
    const result = JSON.parse(answer);
    if (["pass", "fail", "insufficient_evidence"].includes(result.verdict) && typeof result.reason === "string") {
      return readable(result.verdict) + " — " + result.reason;
    }
  } catch { return answer; }
  return answer;
}
