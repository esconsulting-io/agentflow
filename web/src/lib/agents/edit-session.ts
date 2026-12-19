// Saved-agent edit session (prototype map section 2). Foundation-owned and framework-free:
// it owns confirmed baselines, per-slice drafts and dirty state, busy state and the last write
// outcome. Scenes add typed slices through ./drafts.ts and never edit this file.
import { clone, createNestedEditor, deepEqual } from "./draft.ts";
import type { NestedEditor } from "./draft.ts";
import { domainOf } from "./drafts.ts";
import type { EditDrafts } from "./drafts.ts";
import { WriteNotSentError, rejected, runWriteSteps, unconfirmed } from "./write-outcome.ts";
import type { WriteOutcome } from "./write-outcome.ts";

export type EditDomain = "config" | "instructions" | "builder";
export type SliceStatus = "pending" | "ready" | "unavailable";
export interface SliceState<T> {
  status: SliceStatus;
  /** Last value confirmed by a read. Undefined until the slice is ready. */
  baseline: T | undefined;
  draft: T | undefined;
  dirty: boolean;
  /** A newer confirmed value that arrived while this slice was dirty. The draft was kept. */
  incoming: T | undefined;
}
export interface EditSnapshot<D> {
  agentId: string;
  editing: boolean;
  busy: boolean;
  dirty: boolean;
  /** Save domains (the part of a slice key before the first dot) with unsaved changes. */
  dirtyDomains: string[];
  slices: { [K in keyof D]?: SliceState<D[K]> };
  /**
   * Save domains whose last write was accepted, or may have been, but not confirmed. A save will not
   * resend such a domain until a read of each of its slices has arrived through `hydrate`.
   */
  unreconciledDomains: string[];
  /** What the still-unconfirmed save sent for each slice it changed, so a later read can be judged against it. Cleared slice by slice as reads arrive. */
  unconfirmedSent: { [K in keyof D]?: D[K] };
  /** Outcome of the most recent save, until the next save starts or the session is cancelled. */
  lastOutcome: WriteOutcome<string[]> | null;
}
/** One save step. `run` resolves the confirmed saved value for each slice it covers. */
export interface EditSaveStep<D> {
  /** Save domain this step commits, for example "config". Skipped when none of its slices is dirty. */
  domain: string;
  /**
   * Set when this domain cannot be saved at all (a registration conflict). The step is not run; it
   * is reported after every runnable step, so it never stops another domain from saving.
   */
  blocked?: unknown;
  /**
   * Resolves the confirmed slices. An "unconfirmed" outcome may carry `observed`: the slices a
   * read returned after the write. They become the baselines with the drafts kept, and the domain
   * is not held for reconciliation, because that read already is the reconciliation.
   */
  run(drafts: { [K in keyof D]?: D[K] }, baselines: { [K in keyof D]?: D[K] }): Promise<WriteOutcome<{ [K in keyof D]?: D[K] }>>;
}
/** Handed out before a read starts. A result is applied only while the ticket is still current. */
export interface ReadTicket { readonly agentId: string; readonly generation: number; readonly versions: ReadonlyMap<PropertyKey, number> }
export interface EditSession<D = EditDrafts> {
  readonly agentId: string;
  snapshot(): EditSnapshot<D>;
  subscribe(listener: (snapshot: EditSnapshot<D>) => void): () => void;
  /** True while this session is still the target; false after `retarget`, so late results are dropped. */
  isCurrent(agentId: string, token: number): boolean;
  /** A token for the current target. Capture it before an async read and check `isCurrent` after. */
  token(): number;
  /**
   * Call before starting a read. Pass the ticket to `hydrate` so a result that is older than a
   * later save, hydrate or agent switch cannot replace the newer confirmed baseline.
   */
  beginRead(): ReadTicket;
  /** Switch to another agent: every baseline, draft, open nested editor and outcome is dropped. A save still running for the previous agent stops before its next step. */
  retarget(agentId: string): void;
  /**
   * A confirmed read arrived. Pass the ticket from `beginRead()` taken before the read started:
   * with a stale ticket the value is ignored and false is returned. A clean slice takes the value.
   * A dirty slice whose draft equals it becomes clean (this reconciles an unconfirmed write). Any
   * other dirty slice keeps its draft and records `incoming`.
   */
  hydrate<K extends keyof D>(slice: K, value: D[K], ticket: ReadTicket): boolean;
  markPending<K extends keyof D>(slice: K): void;
  markUnavailable<K extends keyof D>(slice: K): void;
  /** Resolve a retained background refresh: keep the draft against the new baseline, or take the new value. */
  resolveIncoming<K extends keyof D>(slice: K, choice: "keep-draft" | "take-incoming"): void;
  startEditing(): void;
  /** Leave Edit. Refuses while dirty or busy unless `discard` is true; never leaves while busy. Returns whether it left. */
  stopEditing(options?: { discard?: boolean }): boolean;
  draft<K extends keyof D>(slice: K): D[K] | undefined;
  change<K extends keyof D>(slice: K, value: D[K]): void;
  /** Reset the named slices, or every slice, to the confirmed baselines. Committed writes are not undone. */
  discard(slices?: readonly (keyof D)[]): void;
  isDirty(domain?: string): boolean;
  /** A nested editor over one slice (or part of one): open copies, Apply writes the parent draft. */
  nested<K extends keyof D, T = D[K]>(slice: K, lens?: { get(parent: D[K]): T; set(parent: D[K], value: T): D[K] }): NestedEditor<T>;
  /**
   * Run save steps in order. Clean domains are skipped; each confirmed step becomes the new
   * baseline at once; the first rejected or unconfirmed step stops the rest and keeps their drafts.
   * A step that throws is reported in the outcome, never lost. A confirmed step commits only the
   * slices of its own domain, and must return every dirty slice it saved: a dirty slice it leaves
   * out stays dirty and turns that step into a failure, so an unsent change never reads as saved. A dirty domain with no step, and a domain still unreconciled after an
   * unconfirmed write, are reported as a failed step, so the outcome is "confirmed" only when
   * nothing dirty was left unsaved.
   */
  save(steps: readonly EditSaveStep<D>[], options?: { /** Dirty domains deliberately left for later (a single-section Save). They stay dirty and are not reported. */ leave?: readonly string[] }): Promise<WriteOutcome<string[]>>;
}

export function createEditSession<D = EditDrafts>(agentId: string): EditSession<D> {
  type Slices = Map<keyof D, SliceState<unknown>>;
  let target = agentId, generation = 0, editing = false, busy = false, lastOutcome: WriteOutcome<string[]> | null = null;
  let slices: Slices = new Map();
  /** Bumped whenever a slice's confirmed baseline changes, so older reads can be recognised. */
  let versions = new Map<keyof D, number>();
  /** Open nested editors only. Never replaced, so every editor stays known for as long as it is open. */
  const editors = new Set<NestedEditor<unknown>>();
  /** Slices still waiting for a read after an unconfirmed write, by save domain. */
  let unreconciled = new Map<string, Set<keyof D>>();
  let unconfirmedSent = new Map<keyof D, unknown>();
  const closeEditors = () => { for (const editor of [...editors]) editor.cancel(); };
  const listeners = new Set<(snapshot: EditSnapshot<D>) => void>();
  const entry = (slice: keyof D): SliceState<unknown> => {
    let value = slices.get(slice);
    if (!value) slices.set(slice, value = { status: "pending", baseline: undefined, draft: undefined, dirty: false, incoming: undefined });
    return value;
  };
  const recompute = (state: SliceState<unknown>) => { state.dirty = state.status === "ready" && !deepEqual(state.baseline, state.draft); };
  const dirtyDomains = () => [...new Set([...slices].filter(([, state]) => state.dirty).map(([slice]) => domainOf(String(slice))))];
  const cloneSlice = (state: SliceState<unknown>): SliceState<unknown> => ({
    status: state.status,
    baseline: clone(state.baseline),
    draft: clone(state.draft),
    dirty: state.dirty,
    incoming: clone(state.incoming),
  });
  function snapshot(): EditSnapshot<D> {
    const domains = dirtyDomains();
    return { agentId: target, editing, busy, dirty: domains.length > 0, dirtyDomains: domains, unreconciledDomains: [...unreconciled.keys()], unconfirmedSent: Object.fromEntries([...unconfirmedSent].map(([slice, value]) => [slice, clone(value)])) as EditSnapshot<D>["unconfirmedSent"], lastOutcome, slices: Object.fromEntries([...slices].map(([slice, state]) => [slice, cloneSlice(state)])) as EditSnapshot<D>["slices"] };
  }
  const notify = () => { if (!listeners.size) return; const value = snapshot();for (const listener of [...listeners]) listener(value); };
  function commit(slice: keyof D, value: unknown) {
    // Copy first: a value that cannot be copied must leave the slice exactly as it was, not half loaded.
    const baseline = clone(value), draft = clone(value), state = entry(slice);
    state.status = "ready";state.baseline = baseline;state.draft = draft;state.incoming = undefined;state.dirty = false;
    versions.set(slice, (versions.get(slice) ?? 0) + 1);
  }
  const record = (domain: string, pick: (state: SliceState<unknown>) => unknown) => Object.fromEntries([...slices].filter(([slice, state]) => state.status === "ready" && domainOf(String(slice)) === domain).map(([slice, state]) => [slice, clone(pick(state))])) as { [K in keyof D]?: D[K] };
  const session: EditSession<D> = {
    get agentId() { return target; },
    snapshot,
    subscribe(listener) { listeners.add(listener);return () => { listeners.delete(listener); }; },
    token: () => generation,
    isCurrent: (id, token) => id === target && token === generation,
    beginRead: () => ({ agentId: target, generation, versions: new Map(versions) }),
    retarget(next) {
      closeEditors();
      target = next;generation++;editing = false;busy = false;lastOutcome = null;slices = new Map();versions = new Map();unreconciled = new Map();unconfirmedSent = new Map();notify();
    },
    hydrate(slice, value, ticket) {
      if (!ticket) throw new Error("Pass the ticket from beginRead() so a late read cannot replace newer state.");
      if ((ticket.agentId !== target || ticket.generation !== generation || (ticket.versions.get(slice) ?? 0) !== (versions.get(slice) ?? 0))) return false;
      const state = entry(slice), domain = domainOf(String(slice)), waiting = unreconciled.get(domain);
      // A read of this slice has arrived, so its unconfirmed write is now reconciled either way.
      if (waiting) { waiting.delete(slice);if (!waiting.size) unreconciled.delete(domain); }
      unconfirmedSent.delete(slice);
      if (!state.dirty || deepEqual(state.draft, value)) commit(slice, value);
      else if (deepEqual(state.baseline, value)) state.incoming = undefined;
      else { state.incoming = clone(value);versions.set(slice, (versions.get(slice) ?? 0) + 1); }
      notify();return true;
    },
    markPending(slice) { const state = entry(slice);if (state.status !== "ready") state.status = "pending";notify(); },
    markUnavailable(slice) { const state = entry(slice);if (!state.dirty) { state.status = "unavailable";state.baseline = undefined;state.draft = undefined; }notify(); },
    resolveIncoming(slice, choice) {
      const state = entry(slice);
      if (state.incoming === undefined) return;
      if (choice === "take-incoming") commit(slice, state.incoming);
      else { state.baseline = state.incoming;state.incoming = undefined;recompute(state); }
      notify();
    },
    startEditing() { if (!editing) { editing = true;notify(); } },
    stopEditing(options = {}) {
      if (busy) return false;
      if (dirtyDomains().length && !options.discard) return false;
      closeEditors();
      session.discard();editing = false;lastOutcome = null;notify();return true;
    },
    draft(slice) { const state = slices.get(slice);return state?.status === "ready" ? clone(state.draft) as D[typeof slice] : undefined; },
    change(slice, value) {
      const state = entry(slice);
      if (state.status !== "ready") throw new Error(`The ${String(slice)} draft is not loaded.`);
      if (!editing) throw new Error("Enter Edit before changing a draft.");
      if (busy) throw new Error("A save is in progress.");
      state.draft = clone(value);recompute(state);notify();
    },
    discard(only) {
      for (const [slice, state] of slices) {
        if (only && !only.includes(slice) || state.status !== "ready") continue;
        // An unresolved background refresh is the newest confirmed value, so discarding lands on it.
        if (state.incoming !== undefined) commit(slice, state.incoming);
        else { state.draft = clone(state.baseline);state.dirty = false; }
      }
      notify();
    },
    isDirty(domain) { const domains = dirtyDomains();return domain === undefined ? domains.length > 0 : domains.includes(domain); },
    nested<K extends keyof D, T = D[K]>(slice: K, lens?: { get(parent: D[K]): T; set(parent: D[K], value: T): D[K] }) {
      const read = () => { const value = session.draft(slice);if (value === undefined) throw new Error(`The ${String(slice)} draft is not loaded.`);return value; };
      let openedFor = -1;
      return createNestedEditor<T>({
        read: () => lens ? lens.get(read()) : read() as unknown as T,
        write: value => session.change(slice, lens ? lens.set(read(), value) : value as unknown as D[K]),
      }, { onChange: notify, onOpen: editor => { openedFor = generation;editors.add(editor as NestedEditor<unknown>); }, onClose: editor => { editors.delete(editor as NestedEditor<unknown>); }, valid: () => openedFor === generation });
    },
    async save(steps, options = {}) {
      if (busy) throw new Error("A save is already in progress.");
      const dirty = dirtyDomains(), due = steps.filter(step => dirty.includes(step.domain) && step.blocked === undefined);
      const savedTarget = target, token = generation;
      const current = () => session.isCurrent(savedTarget, token);
      /** The changed drafts each step was given, kept if that step ends unconfirmed. */
      const sentBy = new Map<string, [keyof D, unknown][]>();
      const plan = due.map(step => ({ id: step.domain, run: async () => {
        // An accepted write is never sent twice: it waits for the read that shows what was saved.
        if (unreconciled.has(step.domain)) return unconfirmed(new Error(`The last ${step.domain} save was not confirmed. Reload it before saving again.`));
        sentBy.set(step.domain, [...slices].filter(([slice, state]) => state.dirty && domainOf(String(slice)) === step.domain).map(([slice, state]) => [slice, clone(state.draft)]));
        const outcome = await step.run(record(step.domain, state => state.draft), record(step.domain, state => state.baseline));
        if (outcome.status !== "confirmed" || !current()) return outcome;
        // A dirty slice is saved only if the step returns it. One the step left out was not sent, so the
        // step cannot stand as confirmed: what it did return is committed, and the rest is reported.
        const returned = (outcome.value ?? {}) as Record<string, unknown>;
        const unsaved = [...slices].filter(([slice, state]) => state.dirty && domainOf(String(slice)) === step.domain && !(String(slice) in returned)).map(([slice]) => String(slice));
        if (!unsaved.length) return outcome;
        const saved = [...slices].filter(([slice, state]) => state.dirty && domainOf(String(slice)) === step.domain && String(slice) in returned).map(([slice]) => String(slice));
        for (const [slice, value] of Object.entries(returned)) if (domainOf(slice) === step.domain) commit(slice as keyof D, value);
        notify();
        const error = new WriteNotSentError(unsaved);
        // Something of this domain was saved: that is a partial save, never a refusal.
        return saved.length ? { status: "partial" as const, completed: [], failed: step.domain, remaining: [], cause: "rejected" as const, error, within: { domain: step.domain, saved, unsaved, reason: "unsent" as const } } : rejected(error);
      } }));
      // A dirty domain nobody offered to save must not let the outcome read as "confirmed".
      for (const step of steps) if (step.blocked !== undefined && dirty.includes(step.domain)) plan.push({ id: step.domain, run: async () => rejected(step.blocked) });
      for (const domain of dirty) if (!steps.some(step => step.domain === domain) && !options.leave?.includes(domain)) plan.push({ id: domain, run: async () => rejected(new Error(`Nothing saves the ${domain} changes.`)) });
      busy = true;lastOutcome = null;notify();
      try {
        const outcome = await runWriteSteps(plan, (domain, value) => {
          // A confirmed step is the new baseline immediately, even if a later step fails.
          if (!current()) return;
          // Only its own domain: a saved value for another domain must never replace that domain's draft.
          for (const [slice, saved] of Object.entries((value ?? {}) as Record<string, unknown>)) if (domainOf(slice) === domain) commit(slice as keyof D, saved);
          notify();
        }, current);
        if (current()) {
          const unknown = outcome.status === "unconfirmed" ? plan[0]?.id : outcome.status === "partial" && outcome.cause === "unconfirmed" ? outcome.failed : null;
          const observed = outcome.status === "unconfirmed" || outcome.status === "partial" ? outcome.observed : undefined;
          if (unknown && observed !== undefined && typeof observed === "object" && observed !== null) {
            // The step read the saved state back: adopt it as the baseline and keep the drafts. Nothing is left to reconcile.
            for (const [slice, saved] of Object.entries(observed as Record<string, unknown>)) {
              const state = slices.get(slice as keyof D);
              if (!state || state.status !== "ready" || domainOf(slice) !== unknown) continue;
              // A slice the user never changed follows what was read: a value the save removed as a side effect
              // (sampling a newly chosen model does not support) must not come back as an edit nobody made.
              if (!state.dirty) state.draft = clone(saved);
              state.baseline = clone(saved);state.incoming = undefined;recompute(state);versions.set(slice as keyof D, (versions.get(slice as keyof D) ?? 0) + 1);
            }
          } else if (unknown && !unreconciled.has(unknown)) {
            const waiting = new Set([...slices].filter(([slice, state]) => state.status === "ready" && domainOf(String(slice)) === unknown).map(([slice]) => slice));
            if (waiting.size) { unreconciled.set(unknown, waiting);for (const [slice, value] of sentBy.get(unknown) ?? []) unconfirmedSent.set(slice, value); }
          }
          lastOutcome = outcome;
        }
        return outcome;
      } finally {
        if (current()) { busy = false;notify(); }
      }
    },
  };
  return session;
}
