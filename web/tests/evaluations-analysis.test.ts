import assert from "node:assert/strict";
import test from "node:test";
import {
  bestAtTarget, canReviewAnswers, candidateStats, dominatedBy, estimateRunCost, familyColor, judgeAgreement, modelFamily, nearestRank, paretoFrontier, questionDifficulty,
  runProgress, wilsonInterval, worstOutcome,
} from "../src/lib/evaluations/analysis.ts";
import type { CandidateStats } from "../src/lib/evaluations/analysis.ts";
import { answerDiff, maxDiffLength } from "../src/lib/evaluations/answer-diff.ts";
import type { Attempt, CandidateReport, Metric, Report, Run } from "../src/lib/evaluations/contracts.ts";

test("launch estimate prices each turn, one judge per answer and no second judge for calibration", () => {
  const model = { id: "a", name: "A", reasoning: [], judge: true, rates: { input: 1, output: 2 } };
  const models = [model, { ...model, id: "b", rates: { input: 2, output: 4 } }];
  assert.equal(estimateRunCost(models, ["a", "b"], "a", [1, 2], 2), (3 * 63 + 2 * 12) * 2);
  assert.equal(estimateRunCost(models, ["a", "b"], null, [1, 1], 2), 72);
  assert.equal(estimateRunCost(models, ["a", "unknown"], "a", [1], 1), null);
  assert.equal(estimateRunCost(models, ["a"], "unknown", [1], 1), null);
});

const judge = { model_id: "judge", reasoning: { mode: "default" } };
const metric = (value: number | null, unit: string, status = value === null ? "incomplete" : "available"): Metric => ({ value, unit, status });

type Outcome = "pass" | "fail" | "error" | "running" | "unjudged";
function attempt(position: number, question: number, outcome: Outcome, extra: Partial<Attempt> = {}): Attempt {
  const status = outcome === "running" ? "running" : outcome === "error" ? "failed" : "completed";
  return {
    id: `a-${position}-${question}-${extra.attempt_number ?? 1}`, question_id: `q-${question}`, agent_id: "agent", model_id: `model-${position}`,
    reasoning: { mode: "default" }, candidate_position: position, attempt_number: 1, conversation_id: null, candidate_answer: null, status,
    error: outcome === "error" ? "boom" : null, error_category: outcome === "error" ? "timeout" : null,
    judge_attempts: outcome === "pass" || outcome === "fail" ? [{ ...judge, id: `j-${position}-${question}-${extra.attempt_number ?? 1}`, attempt_number: 1,
      conversation_id: null, status: "completed", verdict: { verdict: outcome, reason: "Because." } }] : [],
    metrics: { cost: metric(0.01, "usd_total"), execution_time: metric(1 + position, "seconds_total"), llm_calls: 2, tool_calls: 1,
      tokens: { status: "available", total: 30, input: 10, output: 15, reasoning: 5, cached: 0 } },
    ...extra,
  };
}
function run(attempts: Attempt[], status: Run["status"] = "completed"): Run {
  const questions = [...new Set(attempts.map(item => item.question_id))].sort();
  return {
    id: "run", owner_user_id: "me", status, created_at: "2026-12-01T00:00:00Z", updated_at: "2026-12-01T00:00:00Z",
    question_set_ids: ["set"], max_cost_usd: null, judge,
    questions: questions.map((id, position) => ({ id, position, scenario_id: null, eval_environment: null,
      turns: [{ question: id, expected_answer: "x" }], candidate_attempts: attempts.filter(item => item.question_id === id) })),
  };
}
function candidate(position: number, accuracy: number | null, cost: number | null, tokens: number | null = 100, status = "available"): CandidateReport {
  return {
    candidate_position: position, model_id: `model-${position}`, planned_attempts: 4, scored_attempts: 4,
    planned_task_success: metric(accuracy, "ratio"), conditional_accuracy: metric(accuracy, "ratio", accuracy === null ? "incomplete" : status),
    scoring_coverage: metric(1, "ratio"), cost: metric(cost, "usd_per_candidate_execution", cost === null ? "incomplete" : status),
    latency: metric(2, "seconds_per_completed_attempt"), tokens: metric(tokens, "tokens_per_candidate_execution"),
  };
}
function report(candidates: CandidateReport[]): Report {
  return { run_id: "run", status: "completed", questions: [], candidates, total_cost: metric(1, "usd_total"), total_execution_time: metric(1, "seconds_total") };
}
function stats(rows: [number, number | null, number | null][]): CandidateStats[] {
  const attempts = rows.map(([position]) => attempt(position, 1, "pass"));
  return candidateStats(run(attempts), report(rows.map(([position, accuracy, cost]) => candidate(position, accuracy, cost))));
}

test("candidate stats count outcomes, judged attempts, errors, calls and token split from the run", () => {
  const value = run([attempt(0, 1, "pass"), attempt(0, 2, "fail"), attempt(0, 3, "error"), attempt(0, 4, "running"),
    attempt(0, 5, "unjudged", { metrics: { cost: metric(0.01, "usd_total"), execution_time: metric(9, "seconds_total"), tokens: { status: "unavailable", total: null } } })]);
  const [row] = candidateStats(value, report([candidate(0, 0.5, 0.02)]));
  assert.ok(row);
  assert.deepEqual(row.counts, { pass: 1, fail: 1, error: 1, running: 1, unjudged: 1 });
  assert.equal(row.judged, 2);
  assert.equal(row.accuracy, 0.5);
  assert.deepEqual(row.errorsByCategory, [{ category: "timeout", count: 1 }]);
  assert.equal(row.llmCallsPerAttempt, 2);
  assert.equal(row.tokenSplit?.attempts, 2, "only completed attempts with available tokens are split");
  assert.equal(row.tokenSplit?.reasoning, 5);
  assert.equal(row.latencyP50, 1);
  assert.equal(row.latencyP90, 9);
  assert.ok(row.interval && row.interval.low < 0.5 && row.interval.high > 0.5);
});

test("a missing judge receipt affects scoring coverage, then a successful rejudge restores it", () => {
  const saved = attempt(0, 1, "unjudged", { candidate_answer: "Saved answer" });
  const slot = { ...judge, id: "j1", attempt_number: 1, conversation_id: null, status: "unknown",
    error_category: "charge_unknown", verdict: null };
  saved.judge_attempts.push(slot);
  const result = () => candidateStats(run([saved]), report([candidate(0, null, null)]))[0]!;
  assert.deepEqual(result().errorsByCategory, [{ category: "charge_unknown", count: 1 }]);
  assert.equal(result().judged, 0);
  saved.judge_attempts.push({ ...judge, id: "j2", attempt_number: 2, conversation_id: null,
    status: "completed", verdict: { verdict: "pass", reason: "Matches." } });
  assert.equal(result().judged, 1);
  assert.deepEqual(result().errorsByCategory, []);
});

test("Wilson interval and nearest-rank percentiles", () => {
  assert.equal(wilsonInterval(0.5, 0), null);
  const interval = wilsonInterval(0.8, 100)!;
  assert.ok(Math.abs(interval.low - 0.7112) < 1e-3 && Math.abs(interval.high - 0.8666) < 1e-3);
  assert.deepEqual(wilsonInterval(1, 10)?.high, 1);
  assert.equal(nearestRank([], 50), null);
  assert.equal(nearestRank([5, 1, 3, 2, 4], 50), 3);
  assert.equal(nearestRank([5, 1, 3, 2, 4], 90), 5);
  assert.equal(nearestRank([7], 90), 7);
});

test("zero judged attempts leave the interval out", () => {
  const [row] = candidateStats(run([attempt(0, 1, "running")], "running"), report([candidate(0, 0.5, 0.01)]));
  assert.equal(row?.judged, 0);
  assert.equal(row?.interval, null);
});

test("the frontier keeps candidates strictly more accurate than every cheaper one, breaking cost ties by accuracy", () => {
  const rows = stats([[0, 0.6, 0.01], [1, 0.7, 0.01], [2, 0.65, 0.02], [3, 0.9, 0.05], [4, 0.9, 0.08], [5, null, 0.001]]);
  assert.deepEqual(paretoFrontier(rows, "cost"), ["1", "3"]);
  assert.equal(dominatedBy(rows, "2", "cost")?.id, "1");
  assert.equal(dominatedBy(rows, "4", "cost")?.id, "3");
  assert.equal(dominatedBy(rows, "1", "cost"), undefined);
  assert.equal(dominatedBy(rows, "5", "cost"), undefined, "an unplottable candidate has no comparison");
});

test("partial metrics are plotted and unusable ones are not", () => {
  const value = run([attempt(0, 1, "pass"), attempt(1, 1, "pass"), attempt(2, 1, "pass")]);
  const rows = candidateStats(value, report([candidate(0, 0.5, 0.01, 100, "partial"), candidate(1, 0.6, -1), candidate(2, 0.7, 0.03)]));
  assert.equal(rows[0]?.partial, true);
  assert.deepEqual(paretoFrontier(rows, "cost"), ["0", "2"]);
});

test("a single candidate is its own frontier and best value", () => {
  const rows = stats([[0, 0.4, 0.01]]);
  assert.deepEqual(paretoFrontier(rows, "cost"), ["0"]);
  assert.equal(bestAtTarget(rows, "cost", 40)?.id, "0");
  assert.equal(bestAtTarget(rows, "cost", 41), undefined);
});

test("best at target picks the cheapest candidate meeting the target on the chosen axis", () => {
  const value = run([0, 1, 2].map(position => attempt(position, 1, "pass")));
  const rows = candidateStats(value, report([candidate(0, 0.95, 0.05, 50), candidate(1, 0.85, 0.01, 900), candidate(2, 0.8, 0.005, 10)]));
  assert.equal(bestAtTarget(rows, "cost", 80)?.id, "2");
  assert.equal(bestAtTarget(rows, "cost", 85)?.id, "1");
  assert.equal(bestAtTarget(rows, "tokens", 85)?.id, "0");
  assert.equal(bestAtTarget(rows, "cost", Number.NaN), undefined);
});

test("twenty candidates over a hundred questions stay within the compute budget", () => {
  const attempts: Attempt[] = [];
  for (let position = 0; position < 20; position++) {
    for (let question = 0; question < 100; question++) {
      const outcomes: Outcome[] = ["pass", "fail", "pass", "error", "pass"];
      attempts.push(attempt(position, question, outcomes[(position + question) % 5]!));
      attempts.push(attempt(position, question, "pass", { attempt_number: 2, id: `a-${position}-${question}-2` }));
    }
  }
  const value = run(attempts);
  const candidates = Array.from({ length: 20 }, (_, position) => candidate(position, 0.5 + position / 50, 0.001 * (20 - position) + (position % 3) * 0.01));
  const started = performance.now();
  const rows = candidateStats(value, report(candidates));
  const frontier = paretoFrontier(rows, "cost");
  const difficulty = questionDifficulty(value);
  runProgress(value);
  const elapsed = performance.now() - started;
  assert.equal(rows.length, 20);
  assert.ok(frontier.length >= 1 && frontier.length <= 20);
  assert.equal(difficulty.length, 100);
  assert.ok(elapsed < 150, `analysis took ${elapsed.toFixed(1)} ms`);
});

test("question difficulty uses latest attempts, sorts hardest first and puts unjudged questions last", () => {
  const value = run([
    attempt(0, 1, "fail"), attempt(1, 1, "fail"),
    attempt(0, 2, "pass"), attempt(1, 2, "fail"),
    attempt(0, 3, "running"),
    attempt(0, 4, "fail"), attempt(0, 4, "pass", { attempt_number: 2, id: "a-0-4-2" }), attempt(1, 4, "pass"),
  ]);
  assert.deepEqual(questionDifficulty(value).map(item => [item.questionId, item.rate]), [["q-1", 0], ["q-2", 0.5], ["q-4", 1], ["q-3", null]]);
});

test("finished runs stop aging, including the time spent scoring after execution", () => {
  const result = run([attempt(0, 1, "pass")]);
  result.updated_at = "2026-12-01T00:00:08Z";
  const tomorrow = Date.parse("2026-12-02T00:00:00Z");
  assert.equal(runProgress(result, tomorrow).elapsedSeconds, 8);
  assert.equal(runProgress({ ...result, status: "running" }, tomorrow).elapsedSeconds, 86400);
});

test("run progress estimates time remaining from recent throughput and falls back to the whole run", () => {
  const now = Date.parse("2026-12-01T01:00:00Z");
  const done = (index: number, minutesAgo: number) => attempt(0, index, "pass", {
    metrics: { cost: metric(0, "usd_total"), execution_time: metric(1, "seconds_total"),
      started_at: new Date(now - (minutesAgo + 1) * 60_000).toISOString(), completed_at: new Date(now - minutesAgo * 60_000).toISOString() },
  });
  const running = Array.from({ length: 10 }, (_, index) => attempt(1, index, "running"));
  const recent = runProgress(run([...Array.from({ length: 10 }, (_, index) => done(index, 1)), ...running], "running"), now);
  assert.equal(recent.counts.running, 10);
  assert.equal(recent.etaSeconds, 300, "10 completed in the last 5 minutes leaves 10 more in 5 minutes");

  const old = runProgress(run([...Array.from({ length: 10 }, (_, index) => done(index, 50 - index)), ...running], "running"), now);
  assert.ok(old.etaSeconds !== null && Math.abs(old.etaSeconds - 51 * 60) < 1, "falls back to all completed over the run's span");

  const few = runProgress(run([done(0, 1), ...running], "running"), now);
  assert.equal(few.etaSeconds, null, "fewer than 10 completed attempts show no estimate");
  const finished = runProgress(run(Array.from({ length: 12 }, (_, index) => done(index, 1))), now);
  assert.equal(finished.etaSeconds, null);
  assert.equal(finished.scored, 12);
});

test("model family ignores the routing prefix and colours stay stable", () => {
  assert.deepEqual(modelFamily("openrouter/openai/gpt-6-luna"), { provider: "openai", family: "gpt", model: "openai/gpt-6-luna" });
  assert.equal(modelFamily("google/gemini-3-pro").family, "gemini");
  assert.equal(modelFamily("anthropic/claude-sonnet-5", () => "Claude Sonnet 5").family, "claude");
  assert.equal(familyColor("gpt"), familyColor("gpt"));
  assert.match(familyColor("gemini"), /^var\(--acorn-chart-category-[a-z]+\)$/);
});

test("worst outcome orders error, fail, not judged, running, pass", () => {
  assert.equal(worstOutcome(["pass", "running"]), "running");
  assert.equal(worstOutcome(["pass", "fail", "unjudged"]), "fail");
  assert.equal(worstOutcome(["fail", "error"]), "error");
  assert.equal(worstOutcome([]), null);
});

test("answer diff marks only candidate tokens missing from the expected answer", () => {
  const parts = answerDiff('get_weather(city="Paris", unit="c")', 'get_weather(city="Lyon", unit="c")');
  assert.deepEqual(parts?.filter(part => part.changed).map(part => part.text), ["Lyon"]);
  assert.equal(parts?.map(part => part.text).join(""), 'get_weather(city="Lyon", unit="c")');
  assert.deepEqual(answerDiff("same words", "same words"), [{ text: "same words", changed: false }]);
  assert.equal(answerDiff("x".repeat(maxDiffLength + 1), "y"), null);
});

test("blind review only offers the current answer and judgment after scoring finishes", () => {
  const answer = attempt(0, 1, "pass");
  const grade = answer.judge_attempts[0]!;
  grade.human_review_available = true;
  assert.equal(canReviewAnswers(run([answer], "running")), false);
  assert.equal(canReviewAnswers(run([answer])), true);
  assert.equal(canReviewAnswers(run([answer, attempt(0, 1, "fail", { attempt_number: 2 })])), false);
  answer.judge_attempts.push({ ...grade, id: "rescore", attempt_number: 2, human_review_available: false });
  assert.equal(canReviewAnswers(run([answer])), false);
});

test("judge agreement shows scored verdicts without a matched cohort and preserves an explicit empty cohort", () => {
  const result = candidate(0, 0.5, 0.01);
  result.verdict_comparison = { false_passes: 1, false_failures: 0, paired: 0, improved: 0, regressed: 0, repeated: 0, inconsistent: 0 };
  const [item] = candidateStats(run([attempt(0, 1, "pass"), attempt(0, 2, "fail"), attempt(0, 3, "error")]), report([result]));
  assert.deepEqual(judgeAgreement(item!), { passed: 1, scored: 2, false_passes: 1, false_failures: 0 });
  result.matched = { passed: 0, scored: 0, excluded: 3, false_passes: null, false_failures: null };
  assert.deepEqual(judgeAgreement(item!), result.matched);
});
