import type { QuestionFormAnswers, QuestionFormQuestion } from '@es-agentflow/acorn-ui-elements';
import type { Event as ChatEvent } from './chat-wire/chat-events.js';
import type { ChatAnswers, ChatEntry, ChatInteraction } from './live-chat.js';
import { prepareApprovalReview, redactApprovalText } from './chat-approval-review.js';

const text = (value: unknown) => typeof value === 'string' && value.trim() ? value : undefined;
const object = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value);

function question(raw: Record<string, unknown>): QuestionFormQuestion | undefined {
  const id = text(raw.id), prompt = text(raw.prompt);
  if (!id || !prompt) return;
  const options = Array.isArray(raw.options) ? raw.options.filter(object).flatMap(option => {
    const id = text(option.id), label = text(option.label);
    return id && label ? [{ id, label }] : [];
  }) : [];
  if (!options.length) return raw.allow_freeform === true ? { id, prompt, kind: 'free-text' } : undefined;
  if (raw.allow_freeform === true) return { id, prompt, options, kind: 'choice-with-free-text', multiple: raw.allow_multiple === true };
  return { id, prompt, options, kind: raw.allow_multiple === true ? 'multiple-choice' : 'single-choice' };
}

function answerRecord(value: Record<string, unknown>): ChatAnswers {
  return Object.fromEntries(Object.entries(value).flatMap(([id, answer]) =>
    typeof answer === 'string' || Array.isArray(answer) && answer.every(choice => typeof choice === 'string') ? [[id, answer]] : []));
}

export function chatQuestionAnswers(answers: QuestionFormAnswers, questions: readonly QuestionFormQuestion[]): ChatAnswers {
  if (typeof answers === 'string' || Array.isArray(answers)) return questions.length === 1 ? { [questions[0]!.id]: answers } : {};
  return answerRecord(answers);
}

export function interactionEvent(entry: ChatEvent, parentId: string, lookup: (id: string) => ChatEntry | undefined, input?: string): ChatEntry | undefined {
  const isApproval = entry.type === 'approval_required' || entry.type === 'approval_resolved';
  const isQuestion = entry.type === 'question_required' || entry.type === 'question_resolved';
  if (!isApproval && !isQuestion) return;
  const requestId = text(isApproval ? entry.approval_id : entry.question_id);
  if (!requestId || !/^[A-Za-z0-9_-]+$/.test(requestId)) return;
  const id = (isApproval ? 'approval:' : 'question:') + requestId;
  const previous = lookup(id)?.interaction;
  let interaction: ChatInteraction;
  switch (entry.type) {
    case 'approval_required':
    case 'approval_resolved': {
      const existing = previous?.type === 'approval' ? previous : undefined;
      if (entry.type === 'approval_resolved' && entry.resolution !== 'pending') {
        if (!existing || entry.resolution === 'escalated') return;
        const state = entry.resolution === 'timeout' ? 'expired' : entry.resolution === 'modified' ? 'approved' : entry.resolution;
        interaction = { ...existing, state };
      } else {
        if (existing && (existing.state !== 'open' || entry.type === 'approval_resolved')) return;
        const hasArguments = Object.hasOwn(entry.content, 'arguments');
        const supplied = hasArguments ? entry.content.arguments : input;
        const description = text(entry.content.description);
        const prepared = prepareApprovalReview(
          text(entry.content.tool_name) ?? existing?.tool ?? 'Tool',
          supplied,
          entry.content.approval_preview,
          hasArguments && !object(supplied),
        );
        const keepReview = existing && supplied === undefined && !hasArguments && entry.content.approval_preview === undefined;
        interaction = {
          type: 'approval', requestId, state: 'open',

          toolCallId: text(entry.content.call_id) ?? existing?.toolCallId ?? text(entry.call_id),
          tool: keepReview ? existing.tool : prepared.title,
          description: description ? redactApprovalText(description) : existing?.description,
          review: keepReview ? existing.review : prepared.review,
        };
      }
      break;
    }
    case 'question_required': {
      if (previous) return;
      const questions = entry.questions.map(question).filter((value): value is QuestionFormQuestion => !!value);
      if (!questions.length) return;

      const { status, answers } = entry.content;
      const state = status === 'skipped' || status === 'answered' ? status : 'open';
      interaction = { type: 'question', requestId, questions, state, toolCallId: text(entry.content.call_id) ?? text(entry.call_id),
        ...(state === 'answered' && object(answers) && { answers: answerRecord(answers) }) };
      break;
    }
    case 'question_resolved': {
      if (previous?.type !== 'question') return;
      const answers = entry.answers ? answerRecord(entry.answers) : undefined;
      const state = entry.resolution === 'cancelled' || entry.resolution === 'skipped' || entry.resolution === 'answered' && answers && !Object.keys(answers).length ? 'skipped'
        : entry.resolution === 'answered' ? 'answered' : 'unavailable';
      interaction = { ...previous, state, answers };
      break;
    }
  }
  return { id, parentId, kind: 'interaction', text: '', status: interaction.state === 'open' ? 'pending' : 'completed', interaction };
}

export function retireInteraction(entry: ChatEntry): ChatEntry {
  if (entry.interaction?.state !== 'open') return entry;
  const request = entry.interaction;
  const interaction: ChatInteraction = request.type === 'approval' ? { ...request, state: 'cancelled' } : { ...request, state: 'skipped' };
  return { ...entry, status: 'completed', interaction };
}
