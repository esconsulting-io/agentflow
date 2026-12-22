import assert from 'node:assert/strict';
import test from 'node:test';
import { findRecoveredQuestionSet, projectQuestionSetDraft, questionSetCreateKey, questionSetDigest } from '../src/lib/chat-question-set.ts';
import type { ChatEntry } from '../src/lib/live-chat.ts';
import type { QuestionSet, SetInput } from '../src/lib/evaluations/contracts.ts';
import { chatEvaluationsRepository } from '../src/lib/chat-evaluations.ts';
import { createDemoEvaluationsRepository } from '../src/lib/evaluations/demo-repository.ts';
import { evaluationTurnTextLimit, questionSetInput } from '../src/lib/evaluations/state.ts';

const input: SetInput = {
  name: 'Handover checks', eval_environment: null, questions: [{
    scenario_id: null, eval_environment: null, turns: [{ question: 'Where is the checklist?', expected_answer: 'In the handbook.' }],
  }],
};
const block = ['```question-set', JSON.stringify(input), '```'].join('\n');

test('different question-set drafts have independent create keys', async () => {
  const matching = await questionSetCreateKey('conversation', 'draft');
  assert.notEqual(await questionSetCreateKey('conversation', 'another-draft'), matching);
  assert.notEqual(await questionSetCreateKey('another-conversation', 'draft'), matching);
});
function response(text: string, status: ChatEntry['status'] = 'completed'): ChatEntry {
  return { id: 'reply', kind: 'assistant', status, text, timeline: [{ kind: 'text', text }] };
}

test('a fenced example inside another code block remains assistant text', () => {
  const example = response(['````md', block, '````'].join('\n'));
  assert.deepEqual(projectQuestionSetDraft(example), example);
});

test('streaming hides the draft payload until a completed saved response can open it', () => {
  const pending = projectQuestionSetDraft(response('Here is a draft.\n' + block.slice(0, -12), 'pending'));
  assert.equal(pending.text, 'Here is a draft.');
  assert.equal(pending.artifacts, undefined);
  const durable = projectQuestionSetDraft(response('Here is a draft.\n' + block));
  assert.deepEqual(durable.artifacts?.[0]?.questionSetDraft, input);
  assert.deepEqual(durable.timeline?.map(item => item.kind), ['text', 'artifact']);
});

test('malformed final draft remains visible as text', () => {
  const malformed = response('Here is a draft.\n```question-set\n{"name":\n```');
  assert.deepEqual(projectQuestionSetDraft(malformed), malformed);
});

test('question set validation matches Core’s character limit for Unicode text', () => {
  const draft = structuredClone(input);
  const turn = draft.questions[0]!.turns[0]!;
  turn.expected_answer = '😀'.repeat(evaluationTurnTextLimit);
  assert.ok(questionSetInput(draft));
  turn.expected_answer += 'a';
  assert.equal(questionSetInput(draft), null);
});

test('an uncertain create only recovers a unique, independently read match owned by the caller', async () => {
  const startedAt = Date.parse('2026-12-06T17:00:00Z');
  const digest = await questionSetDigest(input);
  assert.ok(digest);
  const made: QuestionSet = {
    ...input, id: 'created', source: 'user', owner_user_id: 'author', created_at: '2026-12-06T17:00:01',
  };
  const old = { ...made, id: 'old', created_at: '2026-12-05T17:00:01Z' };
  const other = { ...made, id: 'other', owner_user_id: 'colleague' };
  const signal = new AbortController().signal;
  const receipt = { phase: 'unconfirmed', startedAt, digest } as const;
  const repo = {
    ...createDemoEvaluationsRepository(),
    viewer: async () => ({ userId: 'author', admin: false }),
    sets: async (cursor: string | null) => cursor === null
      ? { rows: [old, other], next: 'after-other' } : { rows: [made], next: null },
    questionSet: async (id: string) => { assert.equal(id, made.id); return made; },
  };
  assert.equal((await findRecoveredQuestionSet(chatEvaluationsRepository(repo), receipt, signal))?.id, made.id);
  assert.equal(await findRecoveredQuestionSet(chatEvaluationsRepository({
    ...repo, sets: async () => ({ rows: [made, { ...made, id: 'second' }], next: null }),
  }), receipt, signal), undefined);
  assert.equal(await findRecoveredQuestionSet(chatEvaluationsRepository({
    ...repo, questionSet: async () => ({ ...made, name: 'Updated separately' }),
  }), { ...receipt, setId: made.id }, signal), undefined);
});
