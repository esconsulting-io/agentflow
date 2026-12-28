import type { Attempt, CandidateReport, Metric, Reasoning, Report, Run, SetupOptions } from "./contracts.ts";
import { attemptOutcome, latestJudge, runAttemptOutcome, runActive } from "./state.ts";
import type { AttemptOutcome } from "./state.ts";

export function estimateRunCost(models: SetupOptions["models"], candidates: string[], judge: string | null, turnCounts: number[], trials: number) {
  if (!turnCounts.length || !candidates.length) return null;
  const price = (id: string, inputThousands: number) => {
    const rates = models.find(model => model.id === id)?.rates;
    if (rates?.input == null || rates.output == null) return null;
    return inputThousands * rates.input + 0.5 * rates.output;
  };
  const grading = judge === null ? 0 : price(judge, 5);
  if (grading === null) return null;
  const turns = turnCounts.reduce((sum, count) => sum + count, 0);
  let total = 0;
  for (const id of candidates) {
    const answer = price(id, judge === null ? 5 : 20);
    if (answer === null) return null;
    total += turns * answer + turnCounts.length * grading;
  }
  return total * trials;
}

export type OutcomeCounts = Record<AttemptOutcome, number>;
export type ParetoAxis = "cost" | "latency" | "tokens";
export interface Interval { low: number; high: number }
export interface TokenSplit { input: number; output: number; reasoning: number; cached: number; attempts: number }
export interface CandidateStats {
  id: string;
  position: number;
  modelId: string | null;
  reasoning: Reasoning | null;
  report: CandidateReport;
  accuracy: number | null;
  taskSuccess: number | null;
  counts: OutcomeCounts;
  judged: number;
  skillUsage?: { loaded: number; recorded: number };
  interval: Interval | null;
  questionCount?: number;
  changes?: { improved: number; regressed: number; significant: boolean; baseline: number };
  costPerAttempt: number | null;
  totalCost: number | null;
  latencyMean: number | null;
  latencyP50: number | null;
  latencyP90: number | null;
  tokensPerAttempt: number | null;
  tokenSplit: TokenSplit | null;
  llmCallsPerAttempt: number | null;
  toolCallsPerAttempt: number | null;
  errorsByCategory: { category: string; count: number }[];
  scored: number | null;
  planned: number | null;
  partial: boolean;
}

export const emptyCounts = (): OutcomeCounts => ({ pass: 0, fail: 0, error: 0, running: 0, unjudged: 0 });

export function usableMetric(metric: Metric | undefined): number | null {
  if (!metric || (metric.status !== "available" && metric.status !== "partial")) return null;
  const value = metric.value;
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
}
function ratio(metric: Metric): number | null {
  const value = usableMetric(metric);
  if (value === null) return null;
  const scaled = metric.unit === "ratio" ? value : value / 100;
  return scaled <= 1 ? scaled : null;
}

export function wilsonInterval(p: number, n: number, z = 1.96): Interval | null {
  if (!(n > 0) || !Number.isFinite(p) || p < 0 || p > 1) return null;
  const z2 = z * z, denominator = 1 + z2 / n;
  const centre = (p + z2 / (2 * n)) / denominator;
  const margin = (z / denominator) * Math.sqrt(p * (1 - p) / n + z2 / (4 * n * n));
  return { low: Math.max(0, centre - margin), high: Math.min(1, centre + margin) };
}

export function nearestRank(values: readonly number[], percentile: number): number | null {
  if (!values.length) return null;
  const sorted = [...values].sort((a, b) => a - b);
  const rank = Math.max(1, Math.ceil(percentile / 100 * sorted.length));
  return sorted[Math.min(rank, sorted.length) - 1]!;
}

const mean = (values: readonly number[]) => values.length ? values.reduce((sum, value) => sum + value, 0) / values.length : null;
const finite = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value);

export function judgeAgreement({ report, counts, judged }: CandidateStats) {
  if (report.matched) return report.matched;
  return {
    scored: judged, passed: counts.pass,
    false_passes: report.verdict_comparison?.false_passes,
    false_failures: report.verdict_comparison?.false_failures,
  };
}

export function candidateStats(run: Run, report: Report): CandidateStats[] {
  const byPosition = new Map<number, Attempt[]>();
  const current = new Set(run.questions.flatMap(q => latestAttempts(q.candidate_attempts)));
  for (const question of run.questions) {
    for (const attempt of question.candidate_attempts) {
      const list = byPosition.get(attempt.candidate_position);
      if (list) list.push(attempt); else byPosition.set(attempt.candidate_position, [attempt]);
    }
  }
  return report.candidates.map(candidate => {
    const attempts = byPosition.get(candidate.candidate_position) ?? [];
    const counts = emptyCounts();
    const errors = new Map<string, number>();
    const latencies: number[] = [], costs: number[] = [], llmCalls: number[] = [], toolCalls: number[] = [];
    const split = { input: 0, output: 0, reasoning: 0, cached: 0, attempts: 0 };
    for (const attempt of attempts) {
      if (finite(attempt.metrics?.cost?.value)) costs.push(attempt.metrics.cost.value);
      if (!current.has(attempt)) continue;
      const judge = latestJudge(attempt);
      const outcome = attemptOutcome(attempt, judge);
      counts[outcome]++;
      if (outcome === "error") {
        const category = attempt.error_category ?? judge?.error_category ?? "uncategorized";
        errors.set(category, (errors.get(category) ?? 0) + 1);
      }
      const metrics = attempt.metrics;
      if (!metrics) continue;
      if (attempt.status !== "completed") continue;
      if (finite(metrics.execution_time?.value) && metrics.execution_time.value >= 0) latencies.push(metrics.execution_time.value);
      if (finite(metrics.llm_calls)) llmCalls.push(metrics.llm_calls);
      if (finite(metrics.tool_calls)) toolCalls.push(metrics.tool_calls);
      const tokens = metrics.tokens;
      if (tokens && tokens.status === "available") {
        split.input += tokens.input ?? 0;
        split.output += tokens.output ?? 0;
        split.reasoning += tokens.reasoning ?? 0;
        split.cached += tokens.cached ?? 0;
        split.attempts++;
      }
    }
    const skills = attempts[0]?.overrides?.skills;
    const recorded = attempts.filter(a => a.status === "completed" && finite(a.metrics?.skill_loads));
    const loaded = recorded.filter(a => a.metrics!.skill_loads! > 0).length;
    const judged = counts.pass + counts.fail;
    const summary = run.trial_summary?.status === "available" ? run.trial_summary : null;
    const comparison = summary?.candidates.find(c => c.candidate_position === candidate.candidate_position);
    const baseline = run.source_evaluation?.baseline_candidate_position ?? 0;
    const bounds = comparison ?? (attempts.some(a => a.attempt_number > 1) ? undefined :
      run.repetition_summary?.candidates.find(c => c.candidate_position === candidate.candidate_position));
    const questionCount = summary?.question_count ?? run.repetition_summary?.question_count;
    const accuracy = candidate.planned_attempts != null && (candidate.scored_attempts ?? judged) < candidate.planned_attempts ? null : ratio(candidate.conditional_accuracy);
    const partial = [candidate.conditional_accuracy, candidate.cost, candidate.latency, candidate.tokens].some(metric => metric.status === "partial");
    return {
      id: String(candidate.candidate_position),
      position: candidate.candidate_position,
      modelId: candidate.model_id ?? attempts[0]?.model_id ?? null,
      reasoning: attempts[0]?.reasoning ?? null,
      report: candidate,
      accuracy,
      taskSuccess: ratio(candidate.planned_task_success),
      counts,
      judged,
      skillUsage: recorded.length && (loaded || skills?.unsaved?.length || skills?.add?.length)
        ? { loaded, recorded: recorded.length } : undefined,
      questionCount,
      changes: comparison && baseline != null && baseline !== candidate.candidate_position
        ? { improved: comparison.improved_questions, regressed: comparison.regressed_questions, significant: comparison.significant_improvement, baseline } : undefined,
      interval: accuracy === null ? null : bounds?.confidence_lower != null && bounds.confidence_upper != null
        ? { low: bounds.confidence_lower, high: bounds.confidence_upper }
        : (run.trials_per_question ?? 1) > 1 ? null : wilsonInterval(accuracy, judged),
      costPerAttempt: usableMetric(candidate.cost),
      totalCost: costs.length ? costs.reduce((sum, value) => sum + value, 0) : null,
      latencyMean: usableMetric(candidate.latency),
      latencyP50: nearestRank(latencies, 50),
      latencyP90: nearestRank(latencies, 90),
      tokensPerAttempt: usableMetric(candidate.tokens),
      tokenSplit: split.attempts ? {
        input: split.input / split.attempts, output: split.output / split.attempts,
        reasoning: split.reasoning / split.attempts, cached: split.cached / split.attempts, attempts: split.attempts,
      } : null,
      llmCallsPerAttempt: mean(llmCalls),
      toolCallsPerAttempt: mean(toolCalls),
      errorsByCategory: [...errors].map(([category, count]) => ({ category, count })).sort((a, b) => b.count - a.count),
      scored: candidate.scored_attempts ?? null,
      planned: candidate.planned_attempts ?? null,
      partial,
    };
  });
}

export function axisValue(stats: CandidateStats, axis: ParetoAxis): number | null {
  const value = axis === "cost" ? stats.costPerAttempt : axis === "tokens" ? stats.tokensPerAttempt : stats.latencyP50;
  return value !== null && Number.isFinite(value) && value >= 0 ? value : null;
}
function plottable(stats: readonly CandidateStats[], axis: ParetoAxis) {
  return stats.flatMap(item => {
    const x = axisValue(item, axis);
    return x === null || item.accuracy === null ? [] : [{ item, x, accuracy: item.accuracy }];
  });
}

export function paretoFrontier(stats: readonly CandidateStats[], axis: ParetoAxis): string[] {
  const sorted = plottable(stats, axis).sort((a, b) => a.x - b.x || b.accuracy - a.accuracy);
  const frontier: string[] = [];
  let best = -Infinity;
  for (const point of sorted) {
    if (point.accuracy > best) { frontier.push(point.item.id); best = point.accuracy; }
  }
  return frontier;
}

export function dominatedBy(stats: readonly CandidateStats[], id: string, axis: ParetoAxis): CandidateStats | undefined {
  const points = plottable(stats, axis);
  const self = points.find(point => point.item.id === id);
  if (!self) return undefined;
  return points.filter(point => point.item.id !== id && point.x <= self.x && point.accuracy >= self.accuracy &&
    (point.x < self.x || point.accuracy > self.accuracy))
    .sort((a, b) => b.accuracy - a.accuracy || a.x - b.x)[0]?.item;
}

export function defaultTarget(stats: readonly CandidateStats[]): number | null {
  const values = stats.flatMap(item => item.accuracy === null ? [] : [item.accuracy]);
  if (!values.length) return null;
  const mean = values.reduce((sum, value) => sum + value, 0) / values.length;
  const deviation = Math.sqrt(values.reduce((sum, value) => sum + (value - mean) ** 2, 0) / values.length);
  return Math.min(100, Math.max(0, Math.round((mean + deviation) * 100)));
}
export function bestAtTarget(stats: readonly CandidateStats[], axis: ParetoAxis, targetPercent: number): CandidateStats | undefined {
  if (!Number.isFinite(targetPercent)) return undefined;
  return plottable(stats, axis).filter(point => point.accuracy * 100 >= targetPercent)
    .sort((a, b) => a.x - b.x || b.accuracy - a.accuracy)[0]?.item;
}

export function canReviewAnswers(run: Run) {
  return !runActive(run) && run.questions.some(q =>
    latestAttempts(q.candidate_attempts).some(a => latestJudge(a)?.human_review_available));
}

export function latestAttempts(attempts: readonly Attempt[]): Attempt[] {
  const latest = new Map<number, Attempt>();
  for (const attempt of attempts) {
    const current = latest.get(attempt.candidate_position);
    if (!current || attempt.attempt_number > current.attempt_number) latest.set(attempt.candidate_position, attempt);
  }
  return [...latest.values()];
}

export interface QuestionDifficulty { questionId: string; position: number; pass: number; fail: number; rate: number | null }
export function questionDifficulty(run: Run): QuestionDifficulty[] {
  return run.questions.map(question => {
    let pass = 0, fail = 0;
    for (const attempt of latestAttempts(question.candidate_attempts)) {
      const outcome = attemptOutcome(attempt);
      if (outcome === "pass") pass++;
      else if (outcome === "fail") fail++;
    }
    return { questionId: question.id, position: question.position, pass, fail, rate: pass + fail ? pass / (pass + fail) : null };
  }).sort((a, b) => a.rate === null ? b.rate === null ? a.position - b.position : 1 : b.rate === null ? -1 : a.rate - b.rate || a.position - b.position);
}

export interface RunProgress {
  counts: OutcomeCounts & { pending: number };
  total: number;
  scored: number;
  completed: number;
  etaSeconds: number | null;
  elapsedSeconds: number | null;
}
const windowMs = 5 * 60_000;
export function runProgress(run: Run, now = Date.now()): RunProgress {
  const counts = { ...emptyCounts(), pending: 0 };
  const completedAt: number[] = [], startedAt: number[] = [];
  let total = 0;
  for (const question of run.questions) {
    for (const attempt of latestAttempts(question.candidate_attempts)) {
      total++;
      counts[runAttemptOutcome(attempt)]++;
      const started = Date.parse(attempt.metrics?.started_at ?? ""), completed = Date.parse(attempt.metrics?.completed_at ?? "");
      if (Number.isFinite(started)) startedAt.push(started);
      if (Number.isFinite(completed)) completedAt.push(completed);
    }
  }
  const created = Date.parse(run.created_at);
  const end = runActive(run) ? now : Date.parse(run.updated_at);
  const elapsedSeconds = Number.isFinite(created) && Number.isFinite(end) ? Math.max(0, (end - created) / 1000) : null;
  let etaSeconds: number | null = null;
  const unfinished = counts.pending + counts.running;
  if (runActive(run) && completedAt.length >= 10 && unfinished > 0) {
    const recent = completedAt.filter(time => now - time <= windowMs && time <= now).length;
    let perMs: number | null = null;
    if (recent >= 10) perMs = recent / windowMs;
    else if (startedAt.length) {
      const span = now - Math.min(...startedAt);
      perMs = span > 0 ? completedAt.length / span : null;
    }
    if (perMs && perMs > 0) etaSeconds = unfinished / perMs / 1000;
  }
  return { counts, total, scored: counts.pass + counts.fail, completed: completedAt.length, etaSeconds, elapsedSeconds };
}

const routingPrefixes = ["openrouter/"];
export function modelFamily(modelId: string | null | undefined, format: (model: string) => string = defaultModelName) {
  let id = (modelId ?? "").trim();
  for (const prefix of routingPrefixes) if (id.toLowerCase().startsWith(prefix)) id = id.slice(prefix.length);
  const provider = id.includes("/") ? id.split("/")[0]!.toLowerCase() : "";
  const name = format(id).trim().toLowerCase();
  const family = name.split(/[\s\-_.:/]+/).find(Boolean) ?? "other";
  return { provider, family, model: id };
}
function defaultModelName(model: string) { return model.split("/").at(-1) ?? model; }

const familyCategories = ["aqua", "coral", "amber", "violet", "sky", "green", "berry", "orange", "teal", "orchid", "rose"] as const;
function hash(value: string) {
  return [...value].reduce((result, char) => Math.imul(result ^ char.charCodeAt(0), 16777619), 2166136261) >>> 0;
}
export function familyColor(family: string) {
  return `var(--acorn-chart-category-${familyCategories[hash(family) % familyCategories.length]})`;
}

const severity: Record<AttemptOutcome, number> = { error: 4, fail: 3, unjudged: 2, running: 1, pass: 0 };
export function worstOutcome(outcomes: readonly AttemptOutcome[]): AttemptOutcome | null {
  return outcomes.reduce<AttemptOutcome | null>((worst, outcome) => worst === null || severity[outcome] > severity[worst] ? outcome : worst, null);
}
