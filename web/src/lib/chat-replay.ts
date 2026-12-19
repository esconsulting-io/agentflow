import type { ComposerDraftInput } from '@esconsulting-io/acorn-ui-elements';

export const chatPath = '/chat/conversations';
export const chatAgents = {
  avery: { id: 'replay-avery', name: 'Avery', description: 'Delivery coordinator' },
  morgan: { id: 'replay-morgan', name: 'Morgan', description: 'Research specialist' },
} as const;
export interface ReplayFile { id: string; name: string; size: number }
export interface ReplayTurn {
  id: string; prompt: string; files: ReplayFile[]; attempt: number;
  status: 'pending' | 'completed' | 'cancelled' | 'failed';
  text: string; tool: boolean; calledAgent: boolean; artifact: boolean;
}
export interface ReplayConversation {
  id: string; title: string; agent: keyof typeof chatAgents; draft: ComposerDraftInput;
  files: ReplayFile[]; turns: ReplayTurn[]; selectedArtifact: string | null;
}
export interface ReplayEvent {
  conversationId: string; turnId: string; attempt: number;
  patch: Partial<Pick<ReplayTurn, 'text' | 'tool' | 'calledAgent' | 'artifact' | 'status'>>;
}
type Schedule = (work: () => void, delay: number) => () => void;
const emptyDraft = (): ComposerDraftInput => ({ parts: [], attachments: [] });
export function createChatReplay(changed: () => void, schedule: Schedule = (work, delay) => {
  const timer = setTimeout(work, delay); return () => clearTimeout(timer);
}) {
  const conversations: ReplayConversation[] = [
    { id: 'delivery', title: 'Delivery review', agent: 'avery', draft: emptyDraft(), files: [], turns: [], selectedArtifact: null },
    { id: 'research', title: 'Research with Morgan', agent: 'morgan', draft: emptyDraft(), files: [], selectedArtifact: null,
      turns: [{ id: 'research-history', prompt: 'Review the supplied launch notes.', files: [], attempt: 1, status: 'completed', text: 'The launch notes agree with the review checklist. The supplied plan keeps review, drafting and verification separate.', tool: true, calledAgent: true, artifact: true }] },
  ];
  let sequence = 0, alive = true;
  const pending = new Map<string, (() => void)[]>();
  const get = (id: string) => conversations.find(item => item.id === id);
  const cancel = (key: string) => { for (const stop of pending.get(key) ?? []) stop(); pending.delete(key); };
  const running = (conversation: ReplayConversation) => [...conversation.turns].reverse().find(turn => turn.status === 'pending');
  const apply = (event: ReplayEvent) => {
    const turn = get(event.conversationId)?.turns.find(item => item.id === event.turnId);
    if (!alive || !turn || turn.attempt !== event.attempt || turn.status !== 'pending') return false;
    Object.assign(turn, event.patch); changed(); return true;
  };
  function start(conversation: ReplayConversation, turn: ReplayTurn, failure = false) {
    const attempt = turn.attempt, key = turn.id;
    cancel(key);
    const emit = (patch: ReplayEvent['patch']) => apply({ conversationId: conversation.id, turnId: turn.id, attempt, patch });
    const steps: [number, ReplayEvent['patch']][] = [
      [350, { text: 'I’m reviewing the supplied delivery notes.', tool: true }],
      [800, { text: 'The checklist has three clear stages. Morgan is reviewing the supporting context.', calledAgent: true }],
      [1400, { text: 'The review is ready. Open the delivery plan to inspect each stage.', artifact: true }],
      [2200, { status: failure ? 'failed' : 'completed', text: failure ? 'The response was interrupted after the plan became available.' : 'The sample delivery plan is ready: review the evidence, prepare the draft, then verify it.' }],
    ];
    const cancellations: (() => void)[] = [];
    pending.set(key, cancellations);
    for (const [delay, patch] of steps) cancellations.push(schedule(() => {
      const accepted = emit(patch);
      if (accepted && patch.status && pending.get(key) === cancellations) pending.delete(key);
    }, delay));
    changed();
  }
  return {
    conversations, get, apply,
    newConversation() {
      const item: ReplayConversation = { id: `conversation-${++sequence}`, title: 'New conversation', agent: 'avery', draft: emptyDraft(), files: [], turns: [], selectedArtifact: null };
      conversations.push(item); changed(); return item;
    },
    draft(id: string, value: ComposerDraftInput) {
      const conversation = get(id); if (!alive || !conversation) return;
      conversation.draft = { parts: value.parts.map(part => ({ ...part })), attachments: value.attachments?.map(file => ({ ...file })) ?? [] }; changed();
    },
    send(id: string, draft: ComposerDraftInput, failure = false) {
      const conversation = get(id), prompt = draft.parts.map(part => part.type === 'text' ? part.text : part.label).join('');
      if (!alive || !conversation || running(conversation) || !prompt.trim() && !draft.attachments?.length || draft.attachments?.some(file => !file.ready)) return false;
      const files = conversation.files.filter(file => draft.attachments?.some(item => item.id === file.id)).map(file => ({ ...file }));
      const turn: ReplayTurn = { id: `turn-${++sequence}`, prompt, files, attempt: 1, status: 'pending', text: '', tool: false, calledAgent: false, artifact: false };
      conversation.turns.push(turn); conversation.title = conversation.turns.length === 1 ? prompt.trim().slice(0, 48) || 'Attachment review' : conversation.title;
      start(conversation, turn, failure); return true;
    },
    stop(id: string) {
      const conversation = get(id), turn = conversation && running(conversation);
      if (!alive || !turn) return false;
      cancel(turn.id); turn.status = 'cancelled'; changed(); return true;
    },
    retry(id: string, turnId: string) {
      const conversation = get(id), turn = conversation?.turns.at(-1);
      if (!alive || !conversation || !turn || turn.id !== turnId || running(conversation)) return false;
      turn.attempt++; turn.status = 'pending'; turn.text = ''; turn.tool = turn.calledAgent = turn.artifact = false;
      conversation.selectedArtifact = null; start(conversation, turn); return true;
    },
    selectArtifact(id: string, turnId: string | null) {
      const conversation = get(id); if (!alive || !conversation || turnId && !conversation.turns.some(turn => turn.id === turnId && turn.artifact)) return;
      conversation.selectedArtifact = turnId; changed();
    },
    addFile(id: string, file: Pick<File, 'name' | 'size'>) {
      const conversation = get(id); if (!alive || !conversation) return null;
      const entry = { id: `replay-file-${++sequence}`, name: file.name, size: file.size };
      conversation.files.push(entry); changed(); return entry;
    },
    dispose() { alive = false; for (const key of pending.keys()) cancel(key); },
  };
}
export type ChatReplay = ReturnType<typeof createChatReplay>;
