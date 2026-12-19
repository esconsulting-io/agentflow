// What is known after a write. Foundation-owned. An error after acceptance never proves rollback,
// so "rejected" (nothing accepted) and "unconfirmed" (accepted, confirming read failed) stay distinct.

export type WriteOutcome<T = void> =
  /** Accepted, and an independent read confirmed the saved value. */
  | { status: "confirmed"; value: T }
  /** Refused before anything was accepted. The same request can be retried unchanged. */
  | { status: "rejected"; error: unknown }
  /**
   * Accepted, or possibly accepted, but not confirmed. Reconcile before retrying. `observed` is the
   * saved state a read returned after the write, when one succeeded: the write is then already
   * reconciled, and what was saved simply differs from what was sent.
   */
  | { status: "unconfirmed"; error: unknown; observed?: unknown }
  /**
   * Earlier steps are committed; `failed` stopped the sequence and `remaining` never ran. `observed`
   * as for "unconfirmed". `within` is set when the failed step itself saved part of its domain: it
   * names what was saved and what was not (slice keys, or labels the step supplied).
   */
  | { status: "partial"; completed: string[]; failed: string; remaining: string[]; cause: "rejected" | "unconfirmed"; error: unknown; observed?: unknown; within?: PartialWithin };

/** What a step that saved only part of its domain did and did not save. */
export interface PartialWithin { domain: string; saved: string[]; unsaved: string[]; /** "unsent" when the unsaved part could not be sent at all, as opposed to sent and not applied. */ reason?: "unsent" }

/** Throw from a repository write when the request was accepted, or may have been, but could not be confirmed. */
export class WriteUnconfirmedError extends Error {
  /** The saved state read back after the write, when that read succeeded but did not show what was sent. */
  readonly observed: unknown;
  constructor(message = "The change was accepted but could not be confirmed.", options?: ErrorOptions & { observed?: unknown }) {
    super(message, options);
    this.name = "WriteUnconfirmedError";
    this.observed = options?.observed;
  }
}
/** Throw when the server definitely refused the write and nothing was saved. */
export class WriteRejectedError extends Error {
  constructor(message = "The change was not accepted.", options?: ErrorOptions) {
    super(message, options);
    this.name = "WriteRejectedError";
  }
}
/** Dirty slices that no step could send, for example because a contribution's other settings never loaded. */
export class WriteNotSentError extends WriteRejectedError {
  readonly slices: readonly string[];
  /** Set when this happened again right after the settings were reloaded, so reloading is not the answer. */
  afterReload = false;
  constructor(slices: readonly string[]) {
    super(`Not saved: ${slices.join(", ")}. Nothing was sent for ${slices.length > 1 ? "them" : "it"}.`);
    this.name = "WriteNotSentError";
    this.slices = slices;
  }
}
export const confirmed = <T>(value: T): WriteOutcome<T> => ({ status: "confirmed", value });
export const rejected = (error: unknown): WriteOutcome<never> => ({ status: "rejected", error });
export const unconfirmed = (error: unknown, observed?: unknown): WriteOutcome<never> => observed === undefined ? { status: "unconfirmed", error } : { status: "unconfirmed", error, observed };

/**
 * True when an error proves the server refused the request: an HTTP 4xx answer (the SDK's
 * `status_code`), or an explicit WriteRejectedError. A network failure, a timeout, a 5xx or a
 * response that could not be parsed proves nothing about whether the write was applied.
 */
export function isDefiniteRejection(error: unknown): boolean {
  if (error instanceof WriteRejectedError) return true;
  if (error instanceof WriteUnconfirmedError) return false;
  const status = typeof error === "object" && error !== null ? (error as { status_code?: unknown }).status_code : undefined;
  return typeof status === "number" && status >= 400 && status < 500;
}
/**
 * Runs the read that confirms an accepted write. Use it for every read that follows a write in a
 * repository operation, so a failure there is reported as "accepted but unconfirmed", not as a rejection.
 */
export async function confirmRead<T>(read: () => Promise<T>, message = "The change was accepted but could not be confirmed. Reload before retrying."): Promise<T> {
  try { return await read(); }
  catch (error) { throw error instanceof WriteUnconfirmedError ? error : new WriteUnconfirmedError(message, { cause: error }); }
}

/**
 * What a thrown write error proves.
 *   "rejected"  nothing was saved: a definite refusal (4xx, WriteRejectedError), or an error raised
 *               before any request left (validation, payload composition). Retry freely.
 *   "unknown"   a request was sent and no definite answer came back: WriteUnconfirmedError, an SDK
 *               error without a 4xx status (5xx, connection), an abort or timeout, or a failed
 *               fetch. The write may have been applied. Reconcile with a read before retrying.
 * Whether a request left is the deciding fact, and an error alone does not always carry it. Pass
 * `sent` when you know: `true` makes every error except a definite refusal "unknown" (a response
 * that could not be parsed after an applied write, for example); `false` makes it "rejected".
 * Repository writes go through `context.writer().send`, which does know and throws
 * WriteRejectedError or WriteUnconfirmedError accordingly. Without `sent`, the error's own shape decides.
 */
export function classifyWriteError(error: unknown, sent?: boolean): "rejected" | "unknown" {
  if (error instanceof WriteUnconfirmedError) return "unknown";
  if (isDefiniteRejection(error)) return "rejected";
  if (sent !== undefined) return sent ? "unknown" : "rejected";
  if (typeof error !== "object" || error === null) return "unknown";
  if ("status_code" in error) return "unknown";
  const { name, message } = error as { name?: unknown; message?: unknown };
  if (name === "AbortError" || name === "TimeoutError") return "unknown";
  if (error instanceof TypeError && /fetch|network|load failed|connection/i.test(String(message))) return "unknown";
  return "rejected";
}
const failed = (error: unknown): WriteOutcome<never> => classifyWriteError(error) === "unknown" ? unconfirmed(error, error instanceof WriteUnconfirmedError ? error.observed : undefined) : rejected(error);

/** Runs one write and classifies a thrown error with `classifyWriteError`. */
export async function outcomeOf<T>(write: () => Promise<T>): Promise<WriteOutcome<T>> {
  try { return confirmed(await write()); }
  catch (error) { return failed(error); }
}

export interface WriteStep { id: string; run(): Promise<WriteOutcome<unknown>> }
/**
 * Runs steps in order and stops at the first one that is not confirmed. Later steps never run.
 * A failure after at least one confirmed step is "partial": the earlier commits stand.
 * A step that throws is classified like `outcomeOf`, so its failure is never lost.
 * `proceed` is asked before each step; returning false stops the sequence as if that step were rejected.
 */
export async function runWriteSteps(steps: readonly WriteStep[], onConfirmed?: (id: string, value: unknown) => void, proceed?: () => boolean): Promise<WriteOutcome<string[]>> {
  const completed: string[] = [];
  for (const [index, step] of steps.entries()) {
    let outcome: WriteOutcome<unknown>;
    if (proceed && !proceed()) outcome = rejected(new Error("The save was superseded before this step started."));
    else {
      try { outcome = await step.run(); }
      catch (error) { outcome = failed(error); }
    }
    if (outcome.status === "confirmed") { completed.push(step.id);onConfirmed?.(step.id, outcome.value);continue; }
    const remaining = steps.slice(index + 1).map(item => item.id);
    if (outcome.status === "partial") return { ...outcome, completed: [...completed, ...outcome.completed], remaining: [...outcome.remaining, ...remaining] };
    if (!completed.length) return outcome;
    return { status: "partial", completed, failed: step.id, remaining, cause: outcome.status, error: outcome.error, ...(outcome.status === "unconfirmed" && outcome.observed !== undefined ? { observed: outcome.observed } : {}) };
  }
  return confirmed(completed);
}
