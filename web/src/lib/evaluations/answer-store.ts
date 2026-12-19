import { shallowReactive } from "vue";
import type { InjectionKey } from "vue";
import type { AttemptAnswer, EvaluationsRepository, QuestionAnswers, Run, RunQuestion } from "./contracts.ts";
import { latestJudge } from "./state.ts";

export type AnswerState = "idle" | "loading" | "ready" | "error";
export interface AnswerEntry {
  readonly state: AnswerState;
  readonly answers?: QuestionAnswers;
  readonly stale: boolean;
  retry(): void;
}
export interface AnswerStore {
  get(questionId: string): AnswerEntry;
  prefetch(questionId: string): void;
  attempt(questionId: string, attemptId: string): AttemptAnswer | undefined;
  loadedText(attemptId: string): string | undefined;
  update(run: Run): void;
  dispose(): void;
}
export const answerStoreKey: InjectionKey<AnswerStore> = Symbol("evaluation-answer-store");

export function questionFingerprint(question: RunQuestion) {
  return question.candidate_attempts.map(attempt => {
    const judge = latestJudge(attempt);
    return `${attempt.id}:${attempt.status}:${attempt.judge_attempts.length}:${judge?.status ?? ""}`;
  }).join("|");
}

export function inlineAnswers(run: Run, question: RunQuestion): QuestionAnswers {
  return {
    run_id: run.id, question_id: question.id,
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

interface Slot {
  state: AnswerState;
  answers?: QuestionAnswers;
  fingerprint: string;
  stale: boolean;
  request?: AbortController;
  generation: number;
}

export function createAnswerStore(options: {
  repository: EvaluationsRepository;
  run: Run;
  onStale?: () => void;
}): AnswerStore {
  let run = options.run;
  const lifetime = new AbortController();
  const slots = shallowReactive(new Map<string, Slot>());
  const key = (questionId: string) => `${run.id}/${questionId}`;
  const question = (questionId: string) => run.questions.find(item => item.id === questionId);

  function slotFor(questionId: string): Slot {
    const id = key(questionId);
    let slot = slots.get(id);
    if (!slot) {
      slot = shallowReactive<Slot>({ state: "idle", fingerprint: "", stale: false, generation: 0 });
      slots.set(id, slot);
    }
    return slot;
  }

  function load(questionId: string, force = false) {
    const slot = slotFor(questionId), current = question(questionId);
    if (!current || lifetime.signal.aborted) return;
    if (!force && (slot.state === "loading" || slot.state === "ready" && !slot.stale)) return;
    const fingerprint = questionFingerprint(current);
    if (!run.answers_omitted) {
      Object.assign(slot, { state: "ready", answers: inlineAnswers(run, current), fingerprint, stale: false });
      return;
    }
    slot.request?.abort();
    const request = new AbortController(), generation = ++slot.generation, requestRun = run;
    slot.request = request;
    if (!slot.answers || slot.state === "error") slot.state = "loading";
    const signal = AbortSignal.any([lifetime.signal, request.signal]);
    options.repository.answers(requestRun, questionId, signal).then(answers => {
      if (signal.aborted || generation !== slot.generation || requestRun.id !== run.id) return;
      Object.assign(slot, { state: "ready", answers, fingerprint, stale: false, request: undefined });
      if (answers.stale) options.onStale?.();
    }, () => {
      if (signal.aborted || generation !== slot.generation) return;
      Object.assign(slot, { state: "error", request: undefined });
    });
  }

  return {
    get(questionId) {
      const slot = slotFor(questionId);
      if (slot.state === "idle" || slot.stale && slot.state !== "loading") load(questionId);
      return {
        get state() { return slot.state; },
        get answers() { return slot.answers; },
        get stale() { return slot.stale; },
        retry: () => load(questionId, true),
      };
    },
    prefetch(questionId) { if (slotFor(questionId).state === "idle") load(questionId); },
    attempt(questionId, attemptId) {
      return slots.get(key(questionId))?.answers?.attempts.find(attempt => attempt.id === attemptId);
    },
    loadedText(attemptId) {
      for (const slot of slots.values()) {
        const found = slot.answers?.attempts.find(attempt => attempt.id === attemptId);
        if (found) return found.candidate_answer ?? undefined;
      }
      return undefined;
    },
    update(next) {
      const changedRun = next.id !== run.id;
      run = next;
      if (changedRun) {
        for (const slot of slots.values()) slot.request?.abort();
        slots.clear();
        return;
      }
      for (const current of next.questions) {
        const slot = slots.get(key(current.id));
        if (!slot || slot.state === "idle") continue;
        if (!next.answers_omitted) {
          Object.assign(slot, { state: "ready", answers: inlineAnswers(next, current), fingerprint: questionFingerprint(current), stale: false });
          continue;
        }
        if (slot.fingerprint !== questionFingerprint(current)) slot.stale = true;
      }
    },
    dispose() {
      lifetime.abort();
      slots.clear();
    },
  };
}
