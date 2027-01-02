import type { ChatEntry, ChatTurnItem } from './live-chat.js';
import { artifactRecord, artifactText } from './chat-artifact-data.js';
import { importQuestions } from './evaluations/transfer.js';
import { questionSetInput, sameQuestionSetContent } from './evaluations/state.js';
import type { EvaluationsRepository, QuestionSet, SetInput } from './evaluations/contracts.js';

export const questionSetArtifactType = 'evaluation_question_set';

export interface QuestionSetChatLink {
  readonly canSave: boolean;
  readonly setId?: string;
}

export interface ChatQuestionSetContext {
  repository: EvaluationsRepository;
  href: (path: string) => string;
  navigate: (event: MouseEvent, path: string) => void;
}

export function questionSetRequest(text: string) {
  return /^\s*\/question-set(?:\s|$)/i.test(text) ||
    /^\s*(?:(?:please|(?:can|could|would) you)\s+)*(?:draft|create|generate|build|make|prepare|write|design)\b[^.!?\n]{0,100}\bquestion[ -]set\b/i.test(text);
}

export const questionSetPrompt = {
  name: 'evaluation_question_set_output',
  message: 'user',
  scope: 'turn',
  mode: 'real_time',
  body: [
    'Draft an evaluation question set for my request. Use the conversation and any sources I provided.',
    'Write a short introduction, then end the reply with one fenced block containing valid JSON. Start the block with ```question-set and close it with ```.',
    'Use this shape: {"name":"Set name","questions":[{"turns":[{"question":"What should the agent answer?","expected_answer":"The correct answer."}]}]}.',
    'Use multiple turns in one question only for a follow-up. Every turn needs a question and a reference answer.',
    'Use supported facts for expected answers. If essential information is missing, ask for it and tell me to reply with /question-set followed by the detail.',
  ].join('\n'),
} as const;

export function questionSetLinkKey(artifactId: string) {
  return 'standalone_question_set:' + artifactId;
}

async function sha256(text: string) {
  const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
  return Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, '0')).join('');
}

export async function questionSetCreateKey(conversationId: string, artifactId: string) {
  return 'chat-question-set:' + await sha256(JSON.stringify([conversationId, artifactId]));
}

export type QuestionSetSaveReceipt =
  | { phase: 'unconfirmed'; digest?: string; startedAt?: number; setId?: string }
  | { phase: 'saved'; setId: string };

export function readQuestionSetSaveReceipt(raw: string | null): QuestionSetSaveReceipt | undefined {
  if (!raw) return;
  if (raw === 'unconfirmed') return { phase: 'unconfirmed' };
  if (!raw.startsWith('{')) return { phase: 'saved', setId: raw };
  try {
    const data = artifactRecord(JSON.parse(raw));
    const setId = artifactText(data.setId);
    if (data.phase === 'saved' && setId) return { phase: 'saved', setId };
    if (data.phase === 'unconfirmed') return {
      phase: 'unconfirmed', setId,
      digest: artifactText(data.digest),
      startedAt: typeof data.startedAt === 'number' && Number.isFinite(data.startedAt) ? data.startedAt : undefined,
    };
  } catch { return undefined; }
}

export async function questionSetDigest(input: SetInput) {
  if (!crypto.subtle) return;
  const plain = {
    name: input.name.trim(), eval_environment: null,
    questions: input.questions.map(({ turns }) => ({
      scenario_id: null, eval_environment: null,
      turns: turns.map(({ question, expected_answer }) => ({ question: question.trim(), expected_answer: expected_answer.trim() })),
    })),
  };
  if (!sameQuestionSetContent(input, plain)) return;
  return sha256(JSON.stringify(plain));
}

export async function findRecoveredQuestionSet(
  repository: Pick<EvaluationsRepository, 'viewer' | 'sets' | 'questionSet'>,
  receipt: Extract<QuestionSetSaveReceipt, { phase: 'unconfirmed' }>,
  signal: AbortSignal,
) {
  if (!receipt.digest) return;
  const { userId } = await repository.viewer(signal);
  const matches = async (set: QuestionSet) =>
    set.source === 'user' && set.owner_user_id === userId && await questionSetDigest(set) === receipt.digest;
  if (receipt.setId) {
    const set = await repository.questionSet(receipt.setId, signal);
    return await matches(set) ? set : undefined;
  }
  if (receipt.startedAt === undefined) return;
  let offset = 0;
  let candidate: QuestionSet | undefined;
  for (;;) {
    const page = await repository.sets(offset, signal);
    for (const set of page.rows) {
      const stamped = set.created_at && (/Z$|[+-]\d\d:\d\d$/.test(set.created_at) ? set.created_at : set.created_at + 'Z');
      if (!stamped || !(Date.parse(stamped) >= receipt.startedAt) || !await matches(set)) continue;
      if (candidate && candidate.id !== set.id) return;
      candidate = set;
    }
    if (!page.hasMore || !page.rows.length) break;
    offset += page.rows.length;
  }
  if (!candidate) return;
  const current = await repository.questionSet(candidate.id, signal);
  return await matches(current) ? current : undefined;
}

function questionSetBlock(text: string) {
  let open: { marker: string; offset: number; body: number; isQuestionSet: boolean } | undefined;
  for (const match of text.matchAll(/^ {0,3}(`{3,}|~{3,})([^\r\n]*)/gm)) {
    const [, marker = '', info = ''] = match;
    if (open) {
      if (marker[0] !== open.marker[0] || marker.length < open.marker.length || info.trim()) continue;
      const end = match.index + match[0].length;
      if (open.isQuestionSet && !text.slice(end).trim()) return { offset: open.offset, json: text.slice(open.body, match.index).trim() };
      open = undefined;
    } else if (marker[0] !== '`' || !info.includes('`')) {
      open = { marker, offset: match.index, body: match.index + match[0].length, isQuestionSet: info.trim().toLowerCase() === 'question-set' };
    }
  }
  return open?.isQuestionSet ? { offset: open.offset } : undefined;
}

function withoutDraftBlock(entry: ChatEntry, offset: number): ChatEntry {
  const text = entry.text.slice(0, offset).trimEnd();
  let remaining = text.length;
  const timeline = entry.timeline?.flatMap<ChatTurnItem>(item => {
    if (item.kind !== 'text') return [item];
    const visible = item.text.slice(0, remaining);
    remaining -= visible.length;
    return visible ? [{ ...item, text: visible }] : [];
  });
  return { ...entry, text, ...(timeline && { timeline }) };
}

export function projectQuestionSetDraft(entry: ChatEntry, durable = true): ChatEntry {
  if (entry.kind !== 'assistant' || (entry.status !== 'completed' && entry.status !== 'pending')) return entry;
  const block = questionSetBlock(entry.text);
  if (!block) return entry;
  if (entry.status === 'pending' || !durable) return withoutDraftBlock(entry, block.offset);
  if (!block.json || block.json.length > 128_000) return entry;
  try {
    const raw = artifactRecord(JSON.parse(block.json));
    const name = artifactText(raw.name);
    if (!name || !Array.isArray(raw.questions)) return entry;
    const questions = importQuestions(JSON.stringify(raw.questions)).map(({ turns }) => ({
      scenario_id: null, eval_environment: null, turns: turns.map(({ question, expected_answer }) => ({ question, expected_answer })),
    }));
    const draft = questionSetInput({ name, eval_environment: null, questions });
    if (!draft) return entry;
    const id = 'question-set:' + (entry.callId ?? entry.id);
    const summary = withoutDraftBlock(entry, block.offset);
    return {
      ...summary,
      artifacts: [...(entry.artifacts ?? []), { id, title: draft.name, type: questionSetArtifactType, state: 'ready', questionSetDraft: draft }],
      ...(summary.timeline && { timeline: [...summary.timeline, { kind: 'artifact', id }] }),
    };
  } catch {
    return entry;
  }
}
