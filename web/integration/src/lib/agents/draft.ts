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

export class NestedEditorConflictError extends Error {
  constructor() { super("The parent draft changed after this editor opened. Reopen it to continue.");this.name = "NestedEditorConflictError"; }
}
export interface NestedEditor<T> {
  readonly open: boolean;

  readonly value: T | undefined;

  readonly dirty: boolean;

  start(): T;
  set(value: T): void;

  apply(): boolean;

  cancel(): void;
}
export function createNestedEditor<T>(parent: { read(): T; write(value: T): void }, hooks: { onChange?(): void; onOpen?(editor: NestedEditor<T>): void; onClose?(editor: NestedEditor<T>): void;  valid?(): boolean } = {}): NestedEditor<T> {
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
