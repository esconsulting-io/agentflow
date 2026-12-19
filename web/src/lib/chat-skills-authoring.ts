import type { SkillsAuthoringBridge, SkillsAuthoringHost, SkillsAuthoringIntent, SkillsAuthoringOccurrence } from './skills-authoring';

export interface SkillsAuthoringTurn {
  id: string; text: string; response: string; status: 'pending' | 'completed' | 'cancelled' | 'failed';
  error: string; occurrences: SkillsAuthoringOccurrence[];
}
export interface SkillsDraftEditor {
  readonly requiresLeaveGuard: boolean;
  readonly contextBlocked: boolean;
  discardLocal(): void | Promise<void>;
}

export function createChatSkillsAuthoring(options: { currentContextKey(): string; navigateToChat(intent: SkillsAuthoringIntent): void | Promise<void> }) {
  const listeners = new Set<() => void>(), accepted = new Set<string>();
  const state: {
    intent: SkillsAuthoringIntent | null; conversationId: string | null; turns: SkillsAuthoringTurn[];
    phase: 'idle' | 'starting' | 'ready' | 'failed'; draft: string; selected: SkillsAuthoringOccurrence | null;
    message: string; leaveOpen: boolean;
  } = { intent: null, conversationId: null, turns: [], phase: 'idle', draft: '', selected: null, message: '', leaveOpen: false };
  let alive = true, epoch = 0, host: SkillsAuthoringHost | null = null, editor: SkillsDraftEditor | null = null;
  let resetRequest: AbortController | null = null, sendRequest: AbortController | null = null;
  let pendingLeave: { accept(): void; decline(): void } | null = null;
  const changed = () => { if (alive) for (const listener of listeners) listener(); };
  const current = () => alive && Boolean(state.intent && host && state.intent.contextKey === options.currentContextKey() && host.key === state.intent.contextKey);
  const running = () => state.turns.some(turn => turn.status === 'pending');
  const contextBlocked = () => Boolean(editor?.contextBlocked);
  const requiresLeave = () => contextBlocked() || Boolean(editor?.requiresLeaveGuard || state.draft.trim() || running() || state.phase === 'starting');
  function stop() {
    sendRequest?.abort(); sendRequest = null;
    for (const turn of state.turns) if (turn.status === 'pending') turn.status = 'cancelled';
    changed();
  }
  function retire() {
    epoch++; resetRequest?.abort(); resetRequest = null; stop();
    pendingLeave?.decline(); pendingLeave = null; editor = null;
  }
  function clear() {
    retire(); host = null; state.intent = null; state.conversationId = null; state.turns = [];
    state.phase = 'idle'; state.draft = ''; state.selected = null; state.message = ''; changed();
  }
  async function guarded(action: () => void | Promise<void>, editorOnly = false): Promise<boolean> {
    if (!current()) return false;
    if (contextBlocked()) { state.message = 'Finish checking the skill draft before leaving.'; changed(); return false; }
    if (!(editorOnly ? editor?.requiresLeaveGuard : requiresLeave())) { await action(); return true; }
    if (pendingLeave) return false;
    const intent = state.intent, generation = epoch;
    return new Promise((resolve, reject) => {
      pendingLeave = {
        accept() {
          pendingLeave = null; state.leaveOpen = false;
          void (async () => {
            if (editor?.requiresLeaveGuard) await editor.discardLocal();
            if (!current() || state.intent !== intent || epoch !== generation) { resolve(false); return; }
            if (!editorOnly) { stop(); resetRequest?.abort(); resetRequest = null; state.draft = ''; }
            changed(); await action(); resolve(true);
          })().catch(reject);
        },
        decline() { pendingLeave = null; state.leaveOpen = false; changed(); resolve(false); },
      };
      state.leaveOpen = true; changed();
    });
  }
  async function deliver(turn: SkillsAuthoringTurn) {
    if (!current() || !state.conversationId || !host) return;
    const request = sendRequest = new AbortController(), generation = epoch, intent = state.intent, adapter = host, conversationId = state.conversationId;
    const valid = () => current() && epoch === generation && state.intent === intent && sendRequest === request && !request.signal.aborted;
    turn.status = 'pending'; turn.error = ''; turn.response = ''; turn.occurrences = []; changed();
    try {
      const result = await adapter.send(conversationId, turn.text, request.signal);
      if (!valid()) return;
      if (result.conversationId !== conversationId) throw Error('The response belongs to another skill conversation.');
      turn.response = result.text; turn.occurrences = result.occurrences; turn.status = 'completed';
    } catch (error) {
      if (valid()) { turn.status = 'failed'; turn.error = error instanceof Error ? error.message : 'The skill response could not be completed.'; }
    } finally { if (sendRequest === request) sendRequest = null; changed(); }
  }
  function send(text: string) {
    if (!current() || state.phase !== 'ready' || running() || !text.trim()) return false;
    state.draft = '';
    const turn: SkillsAuthoringTurn = { id: crypto.randomUUID(), text, response: '', status: 'pending', error: '', occurrences: [] };
    state.turns.push(turn); void deliver(turn); return true;
  }
  const bridge: SkillsAuthoringBridge = { async launch(intent, adapter) {
    if (!alive || intent.contextKey !== options.currentContextKey() || adapter.key !== intent.contextKey) throw Error('The skill workspace changed before Chat accepted the request.');
    if (accepted.has(intent.id)) return;
    if (state.intent && !await guarded(() => undefined)) return;
    clear(); host = adapter; state.intent = intent; accepted.add(intent.id); changed();
    await options.navigateToChat(intent);
  } };
  return {
    kind: 'skills' as const, bridge, state,
    get host() { return host; }, get running() { return running(); }, get contextBlocked() { return contextBlocked(); }, get requiresLeaveGuard() { return requiresLeave(); },
    subscribe(listener: () => void) { listeners.add(listener); return () => { listeners.delete(listener); }; },
    bindEditor(value: SkillsDraftEditor | null) { editor = value; changed(); },
    editorChanged() { changed(); },
    async start() {
      if (!current() || state.phase !== 'idle' || !host) return;
      const request = resetRequest = new AbortController(), generation = epoch, intent = state.intent!, adapter = host;
      const valid = () => current() && epoch === generation && state.intent === intent && resetRequest === request && !request.signal.aborted;
      state.phase = 'starting'; state.message = ''; changed();
      try {
        const id = await adapter.startNewConversation(request.signal);
        if (!valid()) return;
        state.conversationId = id; state.phase = 'ready'; resetRequest = null; send(intent.prompt);
      } catch {
        if (valid()) { state.phase = 'failed'; state.message = 'Could not start a new skill conversation. Reload to try again.'; changed(); }
      } finally { if (resetRequest === request) resetRequest = null; }
    },
    setDraft(value: string) { if (current()) { state.draft = value; changed(); } }, send, stop,
    retry() { const turn = state.turns.at(-1); if (current() && !running() && turn && ['failed', 'cancelled'].includes(turn.status)) void deliver(turn); },
    open(value: SkillsAuthoringOccurrence) { return guarded(() => { editor = null; state.selected = value; state.message = ''; changed(); }, true); },
    close() { return guarded(() => { editor = null; state.selected = null; changed(); }, true); },
    requestWorkspaceLeave(action: () => void | Promise<void>) { return guarded(async () => { await action(); clear(); }); },
    keepEditing() { pendingLeave?.decline(); }, discardChanges() { pendingLeave?.accept(); },
    newConversation() { return guarded(clear); }, retireContext: clear,
    dispose() { if (alive) { clear(); alive = false; listeners.clear(); } },
  };
}
export type ChatSkillsAuthoring = ReturnType<typeof createChatSkillsAuthoring>;
