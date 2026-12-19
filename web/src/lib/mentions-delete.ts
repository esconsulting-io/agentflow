import { computed, onScopeDispose, shallowRef } from 'vue';
import { MentionDeleteRejected, type MentionsHost, type MentionsRepository, type MentionTypeSummary } from './mentions-repository.ts';

export interface MentionDeleteTarget {
  owner: MentionsRepository; contextKey: string; id: string; key: string; label: string;
  operationId: string; discardsDraft: boolean;
}
export interface MentionDeleteView {
  target: MentionDeleteTarget;
  phase: 'confirm' | 'pending' | 'checking' | 'error' | 'unconfirmed';
  message: string;
}
export interface MentionDeletion {
  readonly view: MentionDeleteView | null; readonly locked: boolean; readonly busy: boolean;
  eligible(record: MentionTypeSummary): boolean; lockedId(id: string): boolean;
  open(record: MentionTypeSummary, dirty: boolean): boolean; cancel(): void;
  confirm(): Promise<void>; check(): Promise<void>; retire(): void;
}

export function useMentionDeletion(repository: () => MentionsRepository, access: () => MentionsHost | null,
  selected: () => MentionTypeSummary | null, blocked: (id: string) => boolean,
  removed: (target: MentionDeleteTarget, inventory: MentionTypeSummary[]) => void): MentionDeletion {
  const session = shallowRef<MentionDeleteView | null>(null);
  const journals = new Map<MentionsRepository, Map<string, MentionDeleteView>>();
  let disposed = false;
  function journal(owner: MentionsRepository) {
    let entries = journals.get(owner);
    if (!entries) { entries = new Map(); journals.set(owner, entries); }
    return entries;
  }
  function current(target: MentionDeleteTarget) {
    const identity = selected();
    return !disposed && session.value?.target === target && repository() === target.owner &&
      repository().contextKey === target.contextKey && identity?.id === target.id && identity.key === target.key;
  }
  const view = computed(() => session.value && current(session.value.target) ? session.value : null);
  const locked = computed(() => Boolean(view.value && view.value.phase !== 'error'));
  const busy = computed(() => ['pending', 'checking'].includes(view.value?.phase ?? ''));
  function patch(target: MentionDeleteTarget, phase: MentionDeleteView['phase'], message: string) {
    const next = { target, phase, message };
    journal(target.owner).set(target.id, next);
    if (session.value?.target === target) session.value = next;
  }
  function eligible(record: MentionTypeSummary) {
    const host = access();
    return host?.state === 'ready' && host.canManageTenant === true && host.canDelete === true &&
      !record.locked && Boolean(repository().delete) && !blocked(record.id);
  }
  async function read(target: MentionDeleteTarget) {
    if (!current(target)) return;
    patch(target, 'checking', 'Checking deletion…');
    try {
      const rows = await target.owner.list({ enabledOnly: false }, new AbortController().signal);
      if (!current(target)) return;
      const surviving = rows.find(row => row.id === target.id);
      if (surviving && surviving.key !== target.key) throw new Error('Saved identity changed.');
      if (surviving) {
        patch(target, 'error', 'The mention is still present. Review it before trying Delete again.');
        return;
      }
      journal(target.owner).delete(target.id);
      session.value = null;
      removed(target, structuredClone(rows));
    } catch {
      if (current(target)) patch(target, 'unconfirmed', 'Couldn’t check deletion. The outcome is still unconfirmed.');
    }
  }
  const controller: MentionDeletion = {
    get view() { return view.value; }, get locked() { return locked.value; }, get busy() { return busy.value; },
    eligible, lockedId(id) { return locked.value && view.value?.target.id === id; },
    open(record, dirty) {
      if (disposed || locked.value || !eligible(record) || selected()?.id !== record.id || selected()?.key !== record.key) return false;
      const owner = repository(), retained = journal(owner).get(record.id);
      if (retained?.phase === 'unconfirmed' && retained.target.key === record.key) { session.value = retained; return true; }
      const target: MentionDeleteTarget = { owner, contextKey: owner.contextKey, id: record.id, key: record.key,
        label: record.label || record.key, operationId: crypto.randomUUID(), discardsDraft: dirty };
      session.value = { target, phase: 'confirm', message: '' }; return true;
    },
    cancel() { if (view.value?.phase === 'confirm') { journal(view.value.target.owner).delete(view.value.target.id); session.value = null; } },
    async confirm() {
      const target = view.value?.phase === 'confirm' ? view.value.target : null;
      if (!target) return;
      const record = selected();
      if (!record || !eligible(record)) {
        patch(target, 'error', 'Deletion is no longer available. Review the current mention before continuing.'); return;
      }
      patch(target, 'pending', 'Deleting mention…');
      try {
        await target.owner.delete!({ id: target.id, key: target.key, operationId: target.operationId }, new AbortController().signal);
        if (!current(target)) { patch(target, 'unconfirmed', 'The previous deletion needs an independent check.'); return; }
        await read(target);
      } catch (error) {
        if (!disposed) patch(target, error instanceof MentionDeleteRejected ? 'error' : 'unconfirmed',
          error instanceof MentionDeleteRejected ? error.message : 'The deletion outcome is unconfirmed. Check deletion before trying again.');
      }
    },
    async check() { if (view.value?.phase === 'unconfirmed') await read(view.value.target); },
    retire() {
      const entry = session.value;
      if (entry && ['pending', 'checking', 'unconfirmed'].includes(entry.phase)) patch(entry.target, 'unconfirmed', 'The previous deletion needs an independent check.');
      else if (entry) journal(entry.target.owner).delete(entry.target.id);
      session.value = null;
    },
  };
  onScopeDispose(() => { controller.retire(); disposed = true; });
  return controller;
}
