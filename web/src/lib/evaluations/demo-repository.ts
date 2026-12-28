import type {
  Attempt, BulkInput, BulkKind, CandidateReport, CaseInput, EvaluationsRepository, Judge, Metric, ModelConfig, MonthlyBudget,
  QuestionAnswers, QuestionSet, Run, RunInput, RunQuestion,
} from "./contracts.ts";
import { EvaluationQuestionSetError } from "./contracts.ts";
import type { ChatEntry } from "../live-chat.ts";
import { attempts, canEditQuestionSet, canRetry, newQuestionId, questionInput, questionSetInput, runActive, sameQuestionSetRevision, validInput, withSavedQuestion } from "./state.ts";

const copy = <T>(value: T) => JSON.parse(JSON.stringify(value)) as T;
const viewer = { userId: "Maya Chen", admin: false };
const mainCandidate = { id: "openai/gpt-5.4", name: "GPT-5.4", provider: "openai", reasoning: ["low", "medium", "high"], judge: false };
const fastCandidate = { id: "anthropic/claude-haiku-4-5", name: "Claude Haiku 4.5", provider: "anthropic", reasoning: [], judge: false };
const judgeModel = { id: "openai/gpt-5.4-mini", name: "GPT-5.4 Mini", provider: "openai", reasoning: ["low", "medium", "high"], judge: true };
const models = [mainCandidate, fastCandidate, judgeModel];
const agents = [{ id: "Support agent", name: "Support agent" }];
const judge: ModelConfig = { model_id: judgeModel.id, reasoning: { mode: "default" } };
const monthlyBudget: MonthlyBudget = {
  budget_status: "available",
  budget_unavailable_reason: null,
  shared_budget: { cap_usd: "100.00", settled_usd: "25.00", held_usd: "2.50", remaining_usd: "72.50" },
  user_budget: { cap_usd: "25.00", settled_usd: "6.00", held_usd: "1.00", remaining_usd: "18.00" },
};
const caseFor = (question: string, expected_answer: string): CaseInput =>
  ({ scenario_id: null, eval_environment: null, turns: [{ question, expected_answer }] });
const onboarding = caseFor("What should I do on my first day?", "Start with the onboarding checklist in the handbook.");
const demoSets: QuestionSet[] = [
  { id: "set-onboarding", name: "Onboarding essentials", source: "user", owner_user_id: viewer.userId, eval_environment: null, questions: [onboarding] },
  { id: "set-policies", name: "Shared policies", source: "user", owner_user_id: "demo-policy-owner",
    owner_principal: { principal_id: "demo-policy-owner", display_name: "Jordan Lee" },
    eval_environment: null, questions: [caseFor("Who approves an exception to the policy?", "The support lead approves policy exceptions.")] },
  { id: "set-sample", name: "Support handoff", source: "packaged", owner_user_id: null, eval_environment: null, questions: [caseFor("When should I escalate a support request?", "Escalate unresolved requests to the support lead.")] },
];
const metric = (value: number | null, unit: string): Metric =>
  ({ value, unit, status: value === null ? "incomplete" : "available", reason: value === null ? "No recorded measurement" : null });

function createAttempt(config: RunInput["candidates"][number], agent: string, questionId: string, position: number, id = crypto.randomUUID()): Attempt {
  return {
    id, question_id: questionId, agent_id: agent, model_id: config.model_id, reasoning: config.reasoning,
    candidate_position: position, attempt_number: 1, conversation_id: null, candidate_answer: null, status: "pending", judge_attempts: [],
  };
}
function runFrom(input: RunInput, questions: CaseInput[], id = "demo-" + crypto.randomUUID()): Run {
  const now = new Date().toISOString();
  return {
    id, name: input.name?.trim() || null, status: "queued", owner_user_id: viewer.userId, created_at: now, updated_at: now,
    question_set_ids: input.question_set_ids, max_cost_usd: input.max_cost_usd, judge: input.judge ?? judge,
    questions: questions.map((source, position) => {
      const question: CaseInput = {
        scenario_id: source.scenario_id, eval_environment: source.eval_environment, turns: source.turns,
        ...(source.tool_mocks ? { tool_mocks: source.tool_mocks } : {}),
      };
      const questionId = `${id}-question-${position + 1}`;
      return { ...question, id: questionId, position, candidate_attempts: input.candidates.map((config, i) => createAttempt(config, input.agent_id, questionId, i)) };
    }),
  };
}
function initialRun() {
  const input = {
    agent_id: "Support agent", question_set_ids: ["set-onboarding"], max_cost_usd: "2.00",
    candidates: [
      { model_id: mainCandidate.id, reasoning: { mode: "effort", effort: "low" } },
      { model_id: fastCandidate.id, reasoning: { mode: "default" } },
    ],
  };
  const completed = runFrom(input, [onboarding], "demo-onboarding");
  completed.status = "completed";
  completed.owner_user_id = "Jordan Lee";
  completed.created_at = "2026-11-19T15:30:00Z";
  completed.updated_at = "2026-11-19T15:32:00Z";
  completed.source_evaluation = { session_id: "onboarding", run_id: "demo-queued", stage: "comparison" };
  completed.questions[0]!.candidate_attempts = attempts(completed).map((attempt, index) => ({
    ...attempt, id: `answer-${index + 1}`, status: "completed", conversation_id: `conversation-${index + 1}`,
    candidate_answer: index ? "Consult the onboarding guide." : "Start with the onboarding checklist in the handbook.",
    metrics: { cost: metric(index ? 0.009 : 0.02, "usd"), execution_time: metric(index ? 1.5 : 3.2, "seconds"), tokens: { total: index ? 104 : 189 } },
    judge_attempts: [{ ...judge, id: `judge-${index + 1}`, attempt_number: 1, conversation_id: `judge-conversation-${index + 1}`, status: "completed",
      verdict: index ? { verdict: "fail", reason: "The answer does not identify the checklist or where to find it." } :
        { verdict: "pass", reason: "The answer names the onboarding checklist and the handbook." } }],
  }));
  const queued = runFrom({ ...input, question_set_ids: ["set-policies"] }, demoSets[1]!.questions, "demo-queued");
  queued.owner_user_id = "Jordan Lee";
  return [completed, queued];
}
function summaryRun(run: Run): Run {
  return {
    ...run, answers_omitted: true,
    questions: run.questions.map(question => ({
      ...question,
      candidate_attempts: question.candidate_attempts.map(attempt => ({
        ...attempt, candidate_answer: null,
        judge_attempts: attempt.judge_attempts.map(judge => ({ ...judge, turn_verdicts: null })),
      })),
    })),
  };
}
function questionAnswers(run: Run, questionId: string): QuestionAnswers {
  const question = run.questions.find(item => item.id === questionId);
  if (!question) throw new Error(`Evaluation question '${questionId}' was not found in run '${run.id}'`);
  return {
    run_id: run.id, question_id: questionId,
    attempts: question.candidate_attempts.map(attempt => ({
      id: attempt.id, candidate_position: attempt.candidate_position, attempt_number: attempt.attempt_number,
      status: attempt.status, candidate_answer: attempt.candidate_answer, error: attempt.error ?? null,
      failed_turn: attempt.failed_turn ?? null,
      judge_attempts: attempt.judge_attempts.map(judge => ({
        id: judge.id, attempt_number: judge.attempt_number, status: judge.status, verdict: judge.verdict,
        turn_verdicts: judge.turn_verdicts ?? null, error: judge.error ?? null,
      })),
    })),
  };
}
function listPage<T>(rows: T[], cursor: string | null) {
  const start = Number(cursor ?? 0), end = start + 50;
  return { rows: rows.slice(start, end), next: end < rows.length ? String(end) : null };
}
export function createDemoEvaluationsRepository(): EvaluationsRepository {
  const sets = new Map(demoSets.map(set => [set.id, copy(set.source === "user" ? {
    ...set, updated_at: new Date().toISOString(),
    questions: set.questions.map((question, index) => ({ ...question, id: `question_set_item_${index.toString(16).padStart(24, "0")}` })),
  } : set)]));
  const nextRevision = (set?: QuestionSet | null) => new Date(Math.max(Date.now(), Date.parse(set?.updated_at ?? "") + 1 || 0)).toISOString();
  const runs = new Map(initialRun().map(run => [run.id, run]));
  const requests = new Map<string, string>();
  const runName = (run: Run) => run.id === "demo-onboarding" ? "Support onboarding" : run.question_set_ids.map(id => sets.get(id)?.name ?? "Saved question set").join(", ");
  const find = <T>(map: Map<string, T>, id: string) => {
    const value = map.get(id);
    if (!value) throw new Error("The saved record is unavailable.");
    return value;
  };
  const done = <T>(signal: AbortSignal, value: T): Promise<T> => {
    signal.throwIfAborted();
    return Promise.resolve(copy(value));
  };
  function sourceQuestions(input: RunInput) {
    return input.source_run_id && !input.use_current_question_sets
      ? find(runs, input.source_run_id).questions
      : input.question_set_ids.flatMap(id => find(sets, id).questions);
  }
  function requeue(run: Run, question: RunQuestion, attempt: Attempt) {
    question.candidate_attempts.push({
      ...attempt, id: crypto.randomUUID(), attempt_number: attempt.attempt_number + 1, status: "pending",
      conversation_id: null, candidate_answer: null, judge_attempts: [], metrics: undefined,
    });
    run.status = "queued";
  }
  function rejudge(run: Run, attempt: Attempt, config: ModelConfig) {
    const next: Judge = { ...config, id: crypto.randomUUID(), attempt_number: Math.max(0, ...attempt.judge_attempts.map(item => item.attempt_number)) + 1,
      conversation_id: null, status: "pending", verdict: null };
    attempt.judge_attempts.push(next);
    run.status = "queued";
  }
  function latest(run: Run) {
    return attempts(run).filter(item => canRetry(run, "candidate-attempts", item.id));
  }
  function eligible(run: Run, kind: BulkKind, input: BulkInput) {
    return latest(run).filter(attempt => {
      const judge = attempt.judge_attempts.at(-1);
      if (kind === "rerun-failed") return attempt.status === "failed" ||
        (attempt.status === "unknown" && !!input.include_unknown) ||
        (!input.errors_only && judge?.verdict?.verdict === "fail");
      return attempt.status === "completed" && (input.errors_only ? judge?.status === "failed" :
        !input.only_verdict || judge?.verdict?.verdict === input.only_verdict);
    });
  }
  return {
    key: "demo-evaluations", retire() {},
    viewer: signal => done(signal, viewer),
    sets: (cursor, signal) => done(signal, listPage([...sets.values()], cursor)),
    async questionSet(id, signal) {
      const set = sets.get(id);
      if (!set) throw new EvaluationQuestionSetError("missing", id);
      return done(signal, set);
    },
    environments: signal => done(signal, [{ name: "Support handbook", mocked_tools: ["handbook_search"], live_tools: [] }]),
    mockTools: (_agentId, signal) => done(signal, [{tool_id:"handbook-search",tool_name:"handbook_search",label:"Handbook search"}]),
    mockTemplate: (_id, signal) => done(signal, {tool_id:"handbook-search",tool_name:"handbook_search",contract_hash:"demo-handbook",
      response:{ answer: "Search the help center." }, is_mcp:false,output_schema:null}),
    async saveQuestion(baseline, itemId, question, signal) {
      signal.throwIfAborted();
      const saved = find(sets, baseline.id);
      if (!canEditQuestionSet(saved, viewer)) throw new EvaluationQuestionSetError("access", saved.id);
      if (!sameQuestionSetRevision(saved, baseline)) throw new EvaluationQuestionSetError("conflict", saved.id);
      const input = questionInput(question);
      if (!input) throw new Error("Complete the question before saving.");
      const next = { ...withSavedQuestion(saved, itemId, input), updated_at: nextRevision(saved) };
      if (!questionSetInput(next)) throw new EvaluationQuestionSetError("conflict", saved.id);
      sets.set(saved.id, copy(next));
      return done(signal, next);
    },
    async saveSet(id, draft, signal, { baseline } = {}) {
      signal.throwIfAborted();
      const input = questionSetInput(draft);
      if (!input) throw new Error("Complete the question set.");
      const saved = id ? find(sets, id) : null;
      if (saved && !canEditQuestionSet(saved, viewer)) throw new Error("This question set is read-only.");
      if (saved && baseline && !sameQuestionSetRevision(saved, baseline)) throw new EvaluationQuestionSetError("conflict", saved.id);
      const set: QuestionSet = {
        ...saved, ...input, id: id ?? crypto.randomUUID(), source: "user", owner_user_id: saved?.owner_user_id ?? viewer.userId,
        updated_at: nextRevision(saved), questions: input.questions.map(question => ({ ...question, id: newQuestionId() })),
      };
      sets.set(set.id, copy(set));
      return done(signal, set);
    },
    async deleteSet(id, signal) {
      signal.throwIfAborted();
      if (!canEditQuestionSet(find(sets, id), viewer)) throw new Error("This question set is read-only.");
      sets.delete(id);
    },
    runs: (cursor, signal) => done(signal, listPage([...runs.values()].reverse().map(run => ({
      ...run, first_question: runName(run), question_count: run.questions.length,
      candidate_attempt_count: attempts(run).length, completed_candidate_attempt_count: attempts(run).filter(item => item.status === "completed").length,
      total_cost: metric(run.id === "demo-onboarding" ? 0.029 : null, "usd"), total_execution_time: metric(null, "seconds"),
    })), cursor)),
    run: (id, signal) => done(signal, summaryRun(find(runs, id))),
    answers: (run, questionId, signal) => done(signal, questionAnswers(find(runs, run.id), questionId)),
    report: (run, signal) => {
      const configured = new Map(attempts(run).map(item => [item.candidate_position, item]));
      const candidates: CandidateReport[] = [...configured].map(([position, item]) => {
        const result = item.judge_attempts.at(-1)?.verdict?.verdict;
        const quality = result ? Number(result === "pass") : null;
        return { candidate_position: position, model_id: item.model_id, planned_attempts: 1, scored_attempts: quality === null ? 0 : 1, planned_task_success: metric(quality, "ratio"),
          conditional_accuracy: metric(quality, "ratio"), scoring_coverage: metric(result ? 1 : 0, "ratio"),
          cost: item.metrics?.cost ?? metric(null, "usd"), latency: item.metrics?.execution_time ?? metric(null, "seconds"),
          tokens: metric(item.metrics?.tokens?.total ?? null, "tokens") };
      });
      return done(signal, { run_id: run.id, status: run.status, questions: run.questions.map(question => ({ question_id: question.id })),
        candidates, total_cost: metric(run.id === "demo-onboarding" ? .029 : null, "usd"), total_execution_time: metric(null, "seconds") });
    },
    agentName: (id, signal) => done(signal, agents.find(agent => agent.id === id)?.name ?? null),
    setup: signal => done(signal, { agents, models }),
    monthlyBudget: signal => done(signal, monthlyBudget),
    preflight: (input, signal) => {
      const count = sourceQuestions(input).length * input.candidates.length;
      return done(signal, { ...monthlyBudget, candidate_slots: count, judge_slots: count,
        max_cost_usd: input.max_cost_usd, judge: input.judge ?? judge });
    },
    async launch(input, key, signal) {
      signal.throwIfAborted();
      if (!validInput(input)) throw new Error("Complete the evaluation setup.");
      const previous = requests.get(key);
      if (previous) return done(signal, find(runs, previous));
      const run = runFrom(input, sourceQuestions(input));
      runs.set(run.id, copy(run));
      requests.set(key, run.id);
      return done(signal, run);
    },
    async cancel(id, signal) {
      signal.throwIfAborted();
      const run = find(runs, id);
      if (runActive(run)) {
        run.status = "cancelled";
        for (const attempt of attempts(run)) if (attempt.status === "pending") attempt.status = "not_run";
      }
      return done(signal, run);
    },
    async rerun(run, kind, id, key, signal) {
      signal.throwIfAborted();
      const saved = find(runs, run.id);
      if (requests.has(key)) return done(signal, saved);
      if (!canRetry(saved, kind, id)) throw new Error("This attempt is not available to rerun.");
      const sources = latest(saved);
      if (kind === "judge-attempts") rejudge(saved, attempts(saved).find(item => item.judge_attempts.some(judge => judge.id === id))!, saved.judge);
      else for (const attempt of sources.filter(item => kind === "questions" ? item.question_id === id : item.id === id)) {
        requeue(saved, saved.questions.find(item => item.id === attempt.question_id)!, attempt);
      }
      requests.set(key, saved.id);
      return done(signal, saved);
    },
    bulkPreflight: (run, kind, input, signal) => done(signal, {
      count: eligible(find(runs, run.id), kind, input).length,
      budget_status: "available", budget_unavailable_reason: null,
      max_cost_usd: run.max_cost_usd, judge: input.judge ?? run.judge, projected_cost_usd: null,
    }),
    async bulk(run, kind, input, key, signal) {
      signal.throwIfAborted();
      const saved = find(runs, run.id);
      if (requests.has(key)) return done(signal, saved);
      for (const attempt of eligible(saved, kind, input)) {
        if (kind === "rejudge") rejudge(saved, attempt, input.judge ?? saved.judge);
        else requeue(saved, saved.questions.find(question => question.id === attempt.question_id)!, attempt);
      }
      requests.set(key, saved.id);
      return done(signal, saved);
    },
    async conversation(run, id, signal) {
      for (const question of find(runs, run.id).questions) {
        const attempt = question.candidate_attempts.find(item => item.conversation_id === id || item.judge_attempts.some(judge => judge.conversation_id === id));
        if (attempt) {
          const judge = attempt.judge_attempts.find(item => item.conversation_id === id);
          const turn = question.turns[0]!;
          const responseId = `${id}:response`;
          const entries: ChatEntry[] = [
            { id: `${id}:prompt`, kind: "user", status: "completed", text: judge
              ? `Question: ${turn.question}\n\nExpected answer: ${turn.expected_answer}\n\nCandidate answer: ${attempt.candidate_answer ?? "No answer"}`
              : turn.question },
            { id: responseId, kind: "assistant", status: "completed",
              text: (judge ? judge.verdict?.reason : attempt.candidate_answer) ?? "",
              ...(id === "conversation-2" && { artifacts: [
                { id: "guide-reference", type: "document", title: "Support guide", state: "ready" },
                { id: "failed-map", type: "map", title: "Onboarding map", state: "ready" },
                { id: "onboarding-issue", type: "draft_linear_issue", title: "Onboarding follow-up", state: "ready" },
              ] }) },
          ];
          if (id === "conversation-2") {
            entries.splice(1, 0, { id: `${id}:guide-draft`, kind: "assistant", text: "", status: "failed",
              artifacts: [{ id: "guide-reference", type: "document", title: "Earlier support guide", state: "error" }] });
            entries.push({
              id: `${id}:lookup`, parentId: responseId, kind: "tool", status: "completed",
              name: "Search handbook", input: JSON.stringify({ query: "First day onboarding" }),
              text: JSON.stringify({ section: "First day", source: "Handbook" }),
            });
          }
          const ownerId = run.owner_user_id;
          return done(signal, { id, title: "Recorded conversation", entries, infoAccess: { ownerId, ownerName: ownerId } });
        }
      }
      throw new Error("The recorded conversation is unavailable.");
    },
    async conversationInfo(run, id, signal) {
      const { entries } = await this.conversation(run, id, signal);
      const candidate = attempts(run).find(attempt => attempt.conversation_id === id);
      return done(signal, {
        conversation_id: id, owner_user_id: run.owner_user_id,
        total_cost_usd: String(candidate?.metrics?.cost?.value ?? 0.001),
        message_count: entries.filter(entry => entry.kind === "user" || entry.kind === "assistant").length,
        tool_call_count: entries.filter(entry => entry.kind === "tool").length,
        artifact_count: new Set(entries.flatMap(entry => entry.artifacts?.map(artifact => artifact.id) ?? [])).size,
        duration_seconds: Math.round(candidate?.metrics?.execution_time?.value ?? 1),
      });
    },
    async artifact(run, conversation, id, signal) {
      if (run.id !== "demo-onboarding" || conversation !== "conversation-2") throw new Error("Artifact unavailable.");
      if (id === "failed-map") return done(signal, {
        id, type: "map", title: "Onboarding map", content: {}, generating: false, artifactState: { stream_status: "failed" },
      });
      if (id === "onboarding-issue") return done(signal, {
        id, type: "draft_linear_issue", title: "Onboarding follow-up", content: { title: "Review the onboarding checklist" }, generating: false,
      });
      if (id !== "guide-reference") throw new Error("Artifact unavailable.");
      return done(signal, { id, type: "document", title: "Support guide", content: { section: "First day", source: "Handbook" }, generating: false });
    },
    async improve() { throw new Error("Creating an experiment is unavailable in this workspace."); },
    async adopt() { throw new Error("Adopting changes is unavailable in this workspace."); },
    async validate() { throw new Error("Validation is unavailable in this workspace."); },
  };
}
