import type { ActivityLiveState } from '@es-agentflow/acorn-ui-elements';
import type { ChatEntry } from './live-chat.js';

export const directWorkTransitionsMs = [5_000, 15_000, 30_000] as const;
export type ChatRefinementPhase = 'empty-retry';

const statusCopy = {
  'direct-start': { phase: 'starting', messages: [
    'Thinking',
    'On it',
    'Getting started',
    'Working on it',
    'Give me a moment',
    'Looking into it',
    'Let me check',
    'Let me look into that',
    'Taking a look',
    'I’m on it',
    'One moment',
    'Getting my bearings',
    'Let me think',
    'Checking this out',
    'Let’s see',
    'Reading your message',
    'Let me take a moment',
    'Thinking it over',
    'Getting oriented',
    'Let’s take a look',
  ] },
  'direct-settled': { phase: 'thinking', messages: [
    'Working through this',
    'Putting it together',
    'Considering the best approach',
    'Processing this',
    'Let me think this through',
    'Weighing the options',
    'Sorting through the details',
    'Mapping this out',
    'Following the thread',
    'Connecting the pieces',
    'Working out the details',
    'Making sense of this',
    'Getting this into shape',
    'Finding the best way through',
    'Gathering my thoughts',
    'Finding a starting point',
    'Focusing on what matters',
    'Thinking about how to explain it',
  ] },
  'direct-closer': { phase: 'thinking', messages: [
    'Taking a closer look',
    'Digging into the details',
    'Looking a little deeper',
    'Checking this from a few angles',
    'Following this through',
    'Untangling a few details',
    'Double-checking the tricky parts',
    'Exploring the edge cases',
    'Going one level deeper',
    'Making sure this holds together',
    'Chasing down the details',
    'Taking another pass',
    'Assembling the details',
    'Staying with the thread',
    'Looking at the bigger picture',
    'Considering the context',
    'Thinking through the finer points',
    'Bringing the pieces together',
  ] },
  'direct-long': { phase: 'thinking', messages: [
    'Still working on it',
    'Still with you',
    'Taking a little more time',
    'This one has a few layers',
    'Working through the details',
    'Staying with it',
    'Still making progress',
    'Giving this the time it needs',
    'This is taking a bit longer',
    'Keeping at it',
    'A few more details to work through',
    'Thanks for your patience',
    'Bear with me',
    'Hang tight',
    'Just a bit longer',
    'Crafting something for you',
    'I’m still here',
    'Still thinking this through',
    'Thanks for waiting',
    'Taking some extra time',
  ] },
  'processing-results': { phase: 'writing', messages: [
    'Reviewing what I found',
    'Pulling it all together',
    'Making sense of the results',
    'Connecting the dots',
    'Putting the pieces together',
    'Wrapping things up',
    'Reviewing the details',
  ] },
  'empty-retry': { phase: 'working', messages: [
    'Retrying (empty response)',
    'No response yet — trying again',
    'That came back empty, retrying',
  ] },
  'sub-agent': { phase: 'working', messages: [
    'Working on this',
    'Getting into it',
    'Looking things over',
    'Working through the details',
    'Checking the moving parts',
    'Following this through',
    'Making progress',
    'Taking care of this',
    'Working the next step',
    'Pulling this together',
    'Keeping things moving',
    'Digging into the task',
  ] },
} as const satisfies Record<string, { phase: ActivityLiveState['phase']; messages: readonly [string, ...string[]] }>;

const directWork = ['direct-start', 'direct-settled', 'direct-closer', 'direct-long'] as const;
type StatusCopyPhase = keyof typeof statusCopy;
export type ChatStatusPicker = (phase: StatusCopyPhase | null, callId?: string) => string;
const remainingMessages = new Map<StatusCopyPhase, string[]>();
const lastPicked = new Map<StatusCopyPhase, string>();

function drawStatus(phase: StatusCopyPhase): string {
  let deck = remainingMessages.get(phase);
  if (!deck?.length) {
    deck = [...statusCopy[phase].messages];
    for (let index = deck.length - 1; index > 0; index--) {
      const other = Math.floor(Math.random() * (index + 1));
      [deck[index], deck[other]] = [deck[other]!, deck[index]!];
    }
    if (deck.length > 1 && deck.at(-1) === lastPicked.get(phase)) {
      const last = deck.length - 1;
      [deck[last], deck[last - 1]] = [deck[last - 1]!, deck[last]!];
    }
    remainingMessages.set(phase, deck);
  }
  const message = deck.pop()!;
  lastPicked.set(phase, message);
  return message;
}

export function createChatStatusPicker(): ChatStatusPicker {
  let current: StatusCopyPhase | null = null;
  let message = '';
  const subAgentMessages = new Map<string, string>();
  return (phase, callId) => {
    if (phase === 'sub-agent' && callId) {
      const selected = subAgentMessages.get(callId) ?? drawStatus(phase);
      subAgentMessages.set(callId, selected);
      return selected;
    }
    if (current !== phase) {
      current = phase;
      message = phase ? drawStatus(phase) : '';
    }
    return message;
  };
}

export function activityProgressLabel(progress: ChatEntry['progress']): string | undefined {
  return [progress?.status_label, progress?.status, progress?.title]
    .find((value): value is string => typeof value === 'string' && Boolean(value.trim()))?.trim();
}

export function subAgentLiveStatus(entry: ChatEntry, pick: ChatStatusPicker): ActivityLiveState | undefined {
  if (entry.status !== 'pending') return undefined;
  return { phase: 'working', message: activityProgressLabel(entry.progress) ?? pick('sub-agent', entry.id) };
}

function phrase(phase: StatusCopyPhase, pick: ChatStatusPicker): ActivityLiveState {
  return { phase: statusCopy[phase].phase, message: pick(phase) };
}

export function chatRefinementPhase(content: Record<string, unknown>): ChatRefinementPhase | undefined {
  return content.status === 'retrying_empty_response' ? 'empty-retry' : undefined;
}

function summarizeActiveCalls(active: readonly ChatEntry[]): string {
  const agents = active.filter(entry => entry.kind === 'agent');
  if (agents.length) {
    const first = agents[0]?.name || 'an agent';
    const second = agents[1]?.name || 'another agent';
    if (active.length === 1) return 'Coordinating ' + first;
    if (active.length === 2 && agents.length === 2) return 'Coordinating ' + first + ' and ' + second;
    const others = active.length - 1;
    const noun = agents.length === active.length ? 'other' : 'other step';
    return 'Coordinating ' + first + ' and ' + others + ' ' + noun + (others === 1 ? '' : 's');
  }
  return 'Running ' + active.length + (active.length === 1 ? ' tool' : ' tools');
}

export function mainAgentLiveStatus(
  entry: ChatEntry,
  activeCalls: readonly ChatEntry[],
  hasCalls: boolean,
  elapsed: number,
  stopping: boolean,
  pick: ChatStatusPicker,
): ActivityLiveState | undefined {
  if (entry.status !== 'pending') return undefined;
  if (stopping) {
    pick(null);
    return { phase: 'cancelling', message: 'Stopping response' };
  }
  const progress = activityProgressLabel(entry.progress);
  if (progress) return { phase: 'working', message: progress };
  if (entry.refinement) return phrase(entry.refinement, pick);
  if (activeCalls.length) {
    pick(null);
    return { phase: 'working', message: summarizeActiveCalls(activeCalls) };
  }
  if (hasCalls) return phrase('processing-results', pick);
  const phase = directWorkTransitionsMs.findIndex(transition => elapsed < transition);
  return phrase(directWork[phase] ?? 'direct-long', pick);
}
