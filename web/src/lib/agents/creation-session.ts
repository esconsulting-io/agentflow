// New-agent creation session (prototype map section 2). Foundation-owned and framework-free:
// independent local drafts with no writes before Create, plus the create-then-setup operation
// whose returned ID and completed steps stay known across retries. Scenes add typed slices
// through ./drafts.ts and never edit this file.
//
// Exits from each phase (catalog P07.C and P07.D):
//   idle       cancel() closes and drops the draft.
//   creating   none until the create settles.
//   setup      The agent exists. submit() resumes unfinished steps and never creates again.
//              cancel() refuses, because a silent close would hide unfinished scope setup.
//              leaveSetup() is the explicit exit: it closes creation, keeps the agent, and
//              returns the ID with the steps still pending so the caller can say so (P07.C:
//              "unchanged known-ID recovery closes creation").
//   uncertain  The create may or may not have been applied (P07.D). Only reconcile() leaves it:
//              with the ID a read found, or null when a read proved the agent absent.
//   done       cancel() or start() closes or reopens.
import { clone, createNestedEditor, deepEqual } from "./draft.ts";
import type { NestedEditor } from "./draft.ts";
import type { CreationDrafts } from "./drafts.ts";
import { classifyWriteError, confirmed, rejected, unconfirmed } from "./write-outcome.ts";
import type { WriteOutcome } from "./write-outcome.ts";

export type CreationPhase = "idle" | "creating" | "setup" | "done" | "uncertain";
/** An agent that exists but whose scope setup was left unfinished by `leaveSetup()`. */
export interface IncompleteCreation { createdId: string; completedSteps: string[]; pendingSteps: string[] }
export interface CreationSnapshot<D> {
  open: boolean;
  busy: boolean;
  /** True when any slice differs from the defaults it opened with. */
  dirty: boolean;
  phase: CreationPhase;
  createdId: string | null;
  completedSteps: string[];
  pendingSteps: string[];
  /** A setup step that was accepted, or may have been, but not confirmed. Settle it with `reconcileStep` before retrying. */
  uncertainStep: string | null;
  values: { [K in keyof D]?: D[K] };
  lastOutcome: WriteOutcome<string> | null;
}
export interface CreationSetupStep { id: string; run(createdId: string): Promise<void> }
export interface CreationSubmit<D> {
  /**
   * The one creating write. Resolves the new permanent ID. A failure is classified with
   * `classifyWriteError`: a refusal, or an error raised before a request left (payload
   * composition, validation), keeps the draft and can be retried; a request that left without a
   * definite answer is treated as "may have been created". Repository writes made through
   * `context.writer().send` already throw the right error for each case.
   */
  create(values: { [K in keyof D]?: D[K] }): Promise<string>;
  /** Scope setup after the ID exists, in order. Built from the ID so it can depend on it. */
  setup?(createdId: string): readonly CreationSetupStep[];
}
export interface CreationSession<D = CreationDrafts> {
  snapshot(): CreationSnapshot<D>;
  subscribe(listener: (snapshot: CreationSnapshot<D>) => void): () => void;
  /** Open a fresh draft from the given defaults. Reopening never restores a cancelled draft. */
  start(defaults: { [K in keyof D]?: D[K] }): void;
  /** Close and drop the local draft. Refuses while a create or setup is running or unresolved. */
  cancel(): boolean;
  /** Close creation while setup is unfinished. The agent is kept; nothing is deleted or retried. */
  leaveSetup(): IncompleteCreation;
  value<K extends keyof D>(slice: K): D[K] | undefined;
  change<K extends keyof D>(slice: K, value: D[K]): void;
  /** Restore one slice to the defaults this session opened with. */
  restore<K extends keyof D>(slice: K): void;
  nested<K extends keyof D, T = D[K]>(slice: K, lens?: { get(parent: D[K]): T; set(parent: D[K], value: T): D[K] }): NestedEditor<T>;
  /**
   * Create once, then run setup. A second call after an ID is known never creates again: it
   * resumes only the unfinished setup steps. Resolves "confirmed" with the ID when all is done.
   */
  submit(operation: CreationSubmit<D>): Promise<WriteOutcome<string>>;
  /** Settle an uncertain create: pass the ID found by a read, or null when it is confirmed absent. */
  reconcile(createdId: string | null): void;
  /** Settle an uncertain setup step after reading its state: true when it took effect, false when it did not. */
  reconcileStep(applied: boolean): void;
}

export function createCreationSession<D = CreationDrafts>(): CreationSession<D> {
  type Values = Map<keyof D, unknown>;
  let open = false, busy = false, phase: CreationPhase = "idle", createdId: string | null = null, uncertainStep: string | null = null;
  let defaults: Values = new Map(), values: Values = new Map();
  let completed: string[] = [], pending: string[] = [], lastOutcome: WriteOutcome<string> | null = null;
  /** Open nested editors only. Never replaced, so every editor stays known for as long as it is open. */
  const editors = new Set<NestedEditor<unknown>>();
  /** Bumped whenever the draft is replaced, so an editor opened on an earlier draft cannot apply. */
  let draftEpoch = 0;
  const listeners = new Set<(snapshot: CreationSnapshot<D>) => void>();
  const record = (source: Values) => Object.fromEntries([...source].map(([slice, value]) => [slice, clone(value)])) as { [K in keyof D]?: D[K] };
  function snapshot(): CreationSnapshot<D> {
    return { open, busy, phase, createdId, completedSteps: [...completed], pendingSteps: [...pending], uncertainStep, lastOutcome, values: record(values),
      dirty: [...values].some(([slice, value]) => !deepEqual(value, defaults.get(slice))) };
  }
  const notify = () => { const value = snapshot();for (const listener of [...listeners]) listener(value); };
  const unresolved = () => busy || phase === "setup" || phase === "uncertain";
  const editable = () => {
    if (!open) throw new Error("Open creation before changing the draft.");
    if (busy) throw new Error("Creation is in progress.");
    if (phase !== "idle") throw new Error("The agent has already been submitted; its draft can no longer change.");
  };
  function reset(nextOpen: boolean) {
    for (const editor of [...editors]) editor.cancel();
    draftEpoch++;
    open = nextOpen;phase = "idle";createdId = null;uncertainStep = null;completed = [];pending = [];lastOutcome = null;
  }
  function finish(outcome: WriteOutcome<string>) { lastOutcome = outcome;busy = false;notify();return outcome; }
  const session: CreationSession<D> = {
    snapshot,
    subscribe(listener) { listeners.add(listener);return () => { listeners.delete(listener); }; },
    start(initial) {
      if (unresolved()) throw new Error("Finish or reconcile the current creation first.");
      reset(true);
      defaults = new Map(Object.entries(initial).map(([slice, value]) => [slice as keyof D, clone(value)]));
      values = new Map([...defaults].map(([slice, value]) => [slice, clone(value)]));
      notify();
    },
    cancel() {
      if (unresolved()) return false;
      reset(false);values = new Map();defaults = new Map();notify();return true;
    },
    leaveSetup() {
      if (phase !== "setup" || !createdId) throw new Error("There is no unfinished setup to leave.");
      if (busy) throw new Error("Wait for the running setup step to finish.");
      if (uncertainStep) throw new Error("Reconcile the unconfirmed setup step before leaving.");
      const left: IncompleteCreation = { createdId, completedSteps: [...completed], pendingSteps: [...pending] };
      reset(false);values = new Map();defaults = new Map();notify();return left;
    },
    value(slice) { return values.has(slice) ? clone(values.get(slice)) as D[typeof slice] : undefined; },
    change(slice, value) { editable();values.set(slice, clone(value));notify(); },
    restore(slice) { editable();if (defaults.has(slice)) values.set(slice, clone(defaults.get(slice)));else values.delete(slice);notify(); },
    nested<K extends keyof D, T = D[K]>(slice: K, lens?: { get(parent: D[K]): T; set(parent: D[K], value: T): D[K] }) {
      const read = () => { const value = session.value(slice);if (value === undefined) throw new Error(`The ${String(slice)} draft is not set.`);return value; };
      let openedFor = -1;
      return createNestedEditor<T>({
        read: () => lens ? lens.get(read()) : read() as unknown as T,
        write: value => session.change(slice, lens ? lens.set(read(), value) : value as unknown as D[K]),
      }, { onChange: notify, onOpen: editor => { openedFor = draftEpoch;editors.add(editor as NestedEditor<unknown>); }, onClose: editor => { editors.delete(editor as NestedEditor<unknown>); }, valid: () => openedFor === draftEpoch });
    },
    async submit(operation) {
      if (!open) throw new Error("Open creation before submitting.");
      if (busy) throw new Error("Creation is already in progress.");
      if (phase === "uncertain") throw new Error("Reconcile the earlier create before trying again.");
      if (uncertainStep) throw new Error("Reconcile the unconfirmed setup step before retrying.");
      if (phase === "done" && createdId) return confirmed(createdId);
      busy = true;lastOutcome = null;
      if (!createdId) {
        phase = "creating";notify();
        try { createdId = await operation.create(record(values)); }
        catch (error) {
          // A refusal, or an error before any request left, proves nothing was created: keep the draft.
          if (classifyWriteError(error) === "rejected") { phase = "idle";return finish(rejected(error)); }
          phase = "uncertain";return finish(unconfirmed(error));
        }
        completed = [];
      }
      const id = createdId, steps = operation.setup?.(id) ?? [];
      pending = steps.map(step => step.id).filter(step => !completed.includes(step));
      phase = "setup";notify();
      for (const step of steps) {
        if (completed.includes(step.id)) continue;
        try { await step.run(id); }
        catch (error) {
          const cause = classifyWriteError(error) === "unknown" ? "unconfirmed" : "rejected";
          if (cause === "unconfirmed") uncertainStep = step.id;
          return finish({ status: "partial", completed: ["create", ...completed], failed: step.id, remaining: pending.filter(item => item !== step.id), cause, error });
        }
        completed = [...completed, step.id];pending = pending.filter(item => item !== step.id);notify();
      }
      phase = "done";return finish(confirmed(id));
    },
    reconcile(found) {
      if (phase !== "uncertain") throw new Error("There is no uncertain create to reconcile.");
      createdId = found;phase = found ? "setup" : "idle";lastOutcome = null;notify();
    },
    reconcileStep(applied) {
      if (!uncertainStep) throw new Error("There is no unconfirmed setup step to reconcile.");
      if (applied) { completed = [...completed, uncertainStep];pending = pending.filter(item => item !== uncertainStep); }
      uncertainStep = null;lastOutcome = null;notify();
    },
  };
  return session;
}
