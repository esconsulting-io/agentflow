import { evaluationsPath } from "./contracts.ts";
import type { Attempt, CaseInput, ModelConfig, QuestionSet, RetryKind, Run, RunInput, SetInput, Viewer } from "./contracts.ts";
import { effortLabel } from "../agents/reasoning.ts";
import { deepEqual } from "../agents/draft.ts";

export function canEditQuestionSet(set: QuestionSet, viewer: Viewer | null) {
  return set.source === "user" && viewer !== null && (viewer.admin || set.owner_user_id === viewer.userId);
}

export const emptyCase = () => ({ scenario_id: null, eval_environment: null, turns: [{ question: "", expected_answer: "" }] });
export const evaluationTurnTextLimit = 32_000;

export function exceedsEvaluationTurnTextLimit(text: string) {
  if (text.length <= evaluationTurnTextLimit) return false;
  let count = 0;
  for (const _character of text) {
    if (++count > evaluationTurnTextLimit) return true;
  }
  return false;
}

export function questionSetInput(input: SetInput): SetInput | null {
  const name = input.name.trim();
  if (!name || name.length > 255 || !input.questions.length) return null;
  const questions = input.questions.map(item => ({
    scenario_id: item.scenario_id,
    ...(item.tool_effects_mode != null ? { tool_effects_mode: item.tool_effects_mode } : {}),
    eval_environment: item.eval_environment,
    turns: item.turns.map(turn => ({ ...turn, question: turn.question.trim(), expected_answer: turn.expected_answer.trim() })),
    ...(item.tool_mocks?.length ? { tool_mocks: item.tool_mocks } : {}),
  }));
  if (questions.some(item => {
    const turnIds = item.turns.flatMap(turn => turn.turn_id ?? []);
    const tools = item.tool_mocks?.map(mock => mock.tool_id) ?? [];
    return !item.turns.length || new Set(turnIds).size !== turnIds.length || new Set(tools).size !== tools.length ||
      item.turns.some(turn => {
        const required = turn.required_tool_calls ?? [], forbidden = turn.forbidden_tool_calls ?? [];
        return !turn.question || !turn.expected_answer || exceedsEvaluationTurnTextLimit(turn.question) ||
          exceedsEvaluationTurnTextLimit(turn.expected_answer) || new Set(required).size !== required.length ||
          new Set(forbidden).size !== forbidden.length || required.some(tool => forbidden.includes(tool));
      });
  })) return null;
  const ids = questions.flatMap(item => item.scenario_id === null ? [] : [item.scenario_id]);
  return new Set(ids).size === ids.length ? { name, questions, eval_environment: input.eval_environment } : null;
}

export function sameQuestionSetContent(left: SetInput, right: SetInput): boolean {
  function comparable(input: SetInput) {
    const value = questionSetInput(input);
    return value && {
      ...value,
      questions: value.questions.map(question => ({
        ...question,
        turns: question.turns.map(turn => ({
          ...turn, turn_id: turn.turn_id ?? null,
          required_tool_calls: turn.required_tool_calls ?? [], forbidden_tool_calls: turn.forbidden_tool_calls ?? [],
        })),
      })),
    };
  }
  const expected = comparable(right);
  return expected !== null && deepEqual(comparable(left), expected);
}

export function sameQuestionSetRevision(current: QuestionSet, baseline: QuestionSet): boolean {
  return current.id === baseline.id && current.owner_user_id === baseline.owner_user_id &&
    current.updated_at === baseline.updated_at && sameQuestionSetContent(current, baseline);
}

export function questionInput(question: CaseInput) {
  return questionSetInput({ name: "Question", eval_environment: null, questions: [question] })?.questions[0] ?? null;
}

export function sameQuestionContent(left: CaseInput, right: CaseInput) {
  return sameQuestionSetContent(
    { name: "Question", eval_environment: null, questions: [left] },
    { name: "Question", eval_environment: null, questions: [right] },
  );
}

export function supportsQuestionSave(set: QuestionSet | null | undefined) {
  return Boolean(set?.source === "user" && set.updated_at && set.questions.every(question => question.id));
}

export const newQuestionId = () => `question_set_item_${crypto.randomUUID().replaceAll("-", "")}`;

export function withSavedQuestion(set: QuestionSet, id: string, input: CaseInput): QuestionSet {
  const saved = { ...input, id };
  const questions = set.questions.some(question => question.id === id)
    ? set.questions.map(question => question.id === id ? saved : question)
    : [...set.questions, saved];
  return { ...set, questions };
}

export function confirmsQuestionSave(current: QuestionSet, baseline: QuestionSet, itemId: string, input: CaseInput) {
  const expected = withSavedQuestion(baseline, itemId, input);
  return supportsQuestionSave(current) && current.id === baseline.id && current.owner_user_id === baseline.owner_user_id &&
    current.updated_at !== baseline.updated_at && deepEqual(current.questions.map(q => q.id), expected.questions.map(q => q.id)) &&
    sameQuestionSetContent(current, expected);
}

export function validCap(cap: string) {
  return /^(0|[1-9][0-9]{0,6})(\.[0-9]{1,8})?$/.test(cap) && Number(cap) > 0;
}
export function hasDistinctCandidates(candidates: RunInput["candidates"]) {
  const keys = candidates.map(item => JSON.stringify([
    item.model_id, item.overrides ?? null, item.source_candidate_position ?? null, item.reasoning.mode,
    item.reasoning.effort ?? null, item.reasoning.reasoning_budget_tokens ?? null,
  ]));
  return new Set(keys).size === candidates.length;
}
export const evaluationRunNameLimit = 160;

export function validInput(input: RunInput) {
  const name = input.name?.trim() ?? "";
  return Boolean([...name].length <= evaluationRunNameLimit &&
    input.agent_id && input.question_set_ids.length && new Set(input.question_set_ids).size === input.question_set_ids.length &&
    input.candidates.length && input.candidates.every(item => item.model_id) && hasDistinctCandidates(input.candidates) &&
    (input.max_cost_usd === null || validCap(input.max_cost_usd)));
}

export function reasoningChoice(config: ModelConfig["reasoning"]) {
  if (config.mode === "effort") return config.effort ?? "default";
  return config.mode === "omitted" ? "default" : config.mode;
}
const hiddenReasoning = new Set(["default", "omitted"]);
export function reasoningDisplay(value: string | null | undefined) {
  const text = (value ?? "").trim();
  return hiddenReasoning.has(text.toLowerCase()) ? "" : effortLabel(text);
}
export function evaluationCandidateLabel(label: string, effort?: string) {
  const visible = label.replace(/\s*·\s*(?:omitted|default)(?=\s*(?:·|$))/gi, "").replace(/\s*\((?:omitted|default)\)/gi, "").trim();
  if (!effort) return visible;
  return visible.split(" · ").map((part, index) => index > 0 && effortLabel(part.toLowerCase()) === effort ? effort : part).join(" · ");
}
export function makeReasoning(value: string): ModelConfig["reasoning"] {
  return ["default", "enabled", "disabled"].includes(value) ? { mode: value } : { mode: "effort", effort: value };
}

export function attempts(run: Run) { return run.questions.flatMap(question => question.candidate_attempts); }
export function latestJudge(attempt: Attempt) {
  return attempt.judge_attempts.reduce<Attempt["judge_attempts"][number] | undefined>((latest, judge) =>
    !latest || judge.attempt_number > latest.attempt_number ? judge : latest, undefined);
}
export function attemptReason(attempt: Attempt, judge = latestJudge(attempt)) {
  if (attempt.error_category === "charge_unknown") return "The provider may have charged for this attempt. Retrying may incur another charge.";
  if (judge?.error_category === "charge_unknown") return "The answer was saved without a score. The provider may have charged for judging it. Rerunning the judge may cost extra.";
  return attempt.error || judge?.error || judge?.verdict?.reason;
}

export function attemptOutcome(attempt: Attempt, judge = latestJudge(attempt)): "pass" | "fail" | "error" | "running" | "unjudged" {
  if (["pending", "running"].includes(attempt.status) || ["pending", "running"].includes(judge?.status ?? "")) return "running";
  if (attempt.error || judge?.error || ["failed", "timed_out", "cancelled", "unknown"].includes(attempt.status)
    || ["failed", "timed_out", "cancelled", "unknown"].includes(judge?.status ?? "")) return "error";
  if (judge?.verdict?.verdict === "pass" || judge?.verdict?.verdict === "fail") return judge.verdict.verdict;
  return "unjudged";
}
export type AttemptOutcome = ReturnType<typeof attemptOutcome>;

export function runAttemptOutcome(attempt: Attempt, judge = latestJudge(attempt)): AttemptOutcome | "pending" {
  const outcome = attemptOutcome(attempt, judge);
  if (outcome !== "running") return outcome;
  return attempt.status === "running" || judge?.status === "running" ? "running" : "pending";
}
export type RunAttemptOutcome = ReturnType<typeof runAttemptOutcome>;

export function attemptNeedsReview(outcome: RunAttemptOutcome) {
  return outcome === "fail" || outcome === "error" || outcome === "unjudged";
}

export function runActive(run: Run) {
  return run.status === "queued" || run.status === "running" || attempts(run).some(attempt =>
    ["pending", "running"].includes(attempt.status) || attempt.judge_attempts.some(judge => ["pending", "running"].includes(judge.status)));
}
export function canRetry(run: Run, kind: RetryKind, id: string) {
  if (run.status === "cancelled" || runActive(run)) return false;
  const retryable = (attempt: Attempt) => ["completed", "failed", "cancelled", "not_run", "timed_out", "unknown"].includes(attempt.status);
  if (kind === "questions") return run.questions.some(question => question.id === id && question.candidate_attempts.some(retryable));
  if (kind === "judge-attempts") return attempts(run).some(attempt => attempt.status === "completed" && attempt.judge_attempts.some(judge => judge.id === id && latestJudge(attempt)?.id === id));
  const all = attempts(run), attempt = all.find(attempt => attempt.id === id);
  return Boolean(attempt && retryable(attempt) && !all.some(item => item.question_id === attempt.question_id &&
    item.candidate_position === attempt.candidate_position && item.attempt_number > attempt.attempt_number));
}

export function evaluationHref(run: string, answer?: string) {
  const query = new URLSearchParams({ run });
  if (answer) query.set("answer", answer);
  return evaluationsPath + "?" + query;
}
export type EvaluationParamChanges = Record<string, string | readonly string[] | null>;

export function updateEvaluationParams(current: URLSearchParams, changes: EvaluationParamChanges): URLSearchParams {
  const params = new URLSearchParams(current);
  for (const [key, value] of Object.entries(changes)) {
    if (typeof value === "string") {
      params.set(key, value);
    } else {
      params.delete(key);
      for (const item of value ?? []) params.append(key, item);
    }
  }
  return params;
}

export function evaluationRunTab(params: URLSearchParams): "overview" | "questions" | "settings" {
  const tab = params.get("runTab");
  if (tab === "overview" || tab === "questions" || tab === "settings") return tab;
  return ["answer", "attempt", "candidate", "status", "verdict", "questionView", "questionOutcome", "q"].some(key => params.has(key))
    ? "questions" : "overview";
}
export function evaluationLocation(search: string, hash = "") {
  const params = new URLSearchParams(search), run = params.get("run"), set = run ? null : params.get("set");
  const tab = run ? "results" : set || params.get("tab") === "sets" ? "sets" : "runs";
  const runTab = params.get("runTab");
  const legacyFailure = Boolean(run && (runTab === "failures" ||
    (runTab !== "overview" && runTab !== "questions" && runTab !== "settings" && params.has("failure"))));
  const legacyAnswer = legacyFailure ? params.get("failure") : null;
  const answer = run ? legacyAnswer ?? params.get("answer") ?? params.get("attempt") : null;
  if (legacyFailure) {
    const outcome = params.get("outcome");
    params.set("runTab", "questions");
    params.delete("questionView");
    params.delete("verdict");
    for (const verdict of outcome === "fail" || outcome === "error" ? [outcome] : ["fail", "error"]) {
      params.append("verdict", verdict);
    }
  } else if (run && params.getAll("verdict").includes("failures")) {
    const verdicts = new Set(params.getAll("verdict").flatMap(value => value === "failures" ? ["fail", "error"] : [value]));
    params.delete("verdict");
    for (const verdict of verdicts) params.append("verdict", verdict);
  }
  if (run && params.has("question") && runTab !== "overview" && runTab !== "settings") params.set("runTab", "questions");
  if (run) for (const key of ["failure", "outcome", "compare", "attemptScope", "question"]) params.delete(key);
  params.delete("attempt");
  if (answer) params.set("answer", answer);
  return { params, hash, run, set, tab, answer };
}
