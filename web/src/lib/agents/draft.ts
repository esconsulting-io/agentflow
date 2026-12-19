// Draft primitives shared by the creation and edit sessions. Foundation-owned and framework-free.

export function deepEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (typeof a !== "object" || typeof b !== "object" || a === null || b === null) return false;
  if (Array.isArray(a) !== Array.isArray(b)) return false;
  if (Array.isArray(a) && Array.isArray(b)) return a.length === b.length && a.every((item, index) => deepEqual(item, b[index]));
  const left = Object.keys(a), right = Object.keys(b);
  return left.length === right.length && left.every(key => Object.hasOwn(b, key) && deepEqual((a as Record<string, unknown>)[key], (b as Record<string, unknown>)[key]));
}
export const clone = <T>(value: T): T =>
  value === null || (typeof value !== "object" && typeof value !== "function" && typeof value !== "symbol")
    ? value
    : structuredClone(value);

/** Apply was refused because the part of the parent draft this editor copied has changed since it opened. */
export class NestedEditorConflictError extends Error {
  constructor() { super("The parent draft changed after this editor opened. Reopen it to continue.");this.name = "NestedEditorConflictError"; }
}
export interface NestedEditor<T> {
  readonly open: boolean;
  /** A copy of the modal's own value. Undefined while closed. */
  readonly value: T | undefined;
  /** True when the copy differs from the parent draft it was opened from. */
  readonly dirty: boolean;
  /** Copies the current parent draft. Never writes. */
  start(): T;
  set(value: T): void;
  /**
   * Copies into the parent draft and closes. Returns false when nothing changed. Never persists.
   * Throws NestedEditorConflictError, and stays open, when the copied part of the parent changed
   * meanwhile (for example another editor on the same slice applied first).
   */
  apply(): boolean;
  /** Drops this editor's changes only. The parent draft is untouched. */
  cancel(): void;
}
export function createNestedEditor<T>(parent: { read(): T; write(value: T): void }, hooks: { onChange?(): void; onOpen?(editor: NestedEditor<T>): void; onClose?(editor: NestedEditor<T>): void; /** False once the target the editor opened on is gone. */ valid?(): boolean } = {}): NestedEditor<T> {
  let open = false, origin: T | undefined, value: T | undefined;
  const finish = () => { open = false;origin = undefined;value = undefined;hooks.onClose?.(editor);hooks.onChange?.(); };
  const editor: NestedEditor<T> = {
    get open() { return open; },
    get value() { return open ? clone(value) : undefined; },
    get dirty() { return open && !deepEqual(origin, value); },
    start() {
      if (open) finish();
      origin = clone(parent.read());value = clone(origin);open = true;hooks.onOpen?.(editor);hooks.onChange?.();return clone(value);
    },
    set(next) { if (!open) throw new Error("Open the editor before changing it.");value = clone(next);hooks.onChange?.(); },
    apply() {
      if (!open) throw new Error("Open the editor before applying it.");
      // The owner closes open editors when its target changes; this is the second lock on that door.
      if (hooks.valid && !hooks.valid()) { finish();throw new Error("Open the editor before applying it."); }
      const changed = !deepEqual(origin, value);
      if (changed) {
        if (!deepEqual(parent.read(), origin)) throw new NestedEditorConflictError();
        parent.write(clone(value as T));
      }
      finish();return changed;
    },
    cancel() { if (open) finish(); },
  };
  return editor;
}
