// Everything P12 does to the inside of Acorn ResourceAssignment, in one place. Owner: P12.
//
// ResourceAssignment has no public way to do any of these, and each is recorded as an Acorn
// gap in docs/workflows/scenes/README.md. They rely on the element's own structure, so they are checked by
// browser tests and must be revisited when the Acorn version changes. Nothing here styles anything.
//
// Revisited for Acorn 0.85.0, which rebuilt ResourceAssignment on `acorn-collection`: the header is now the
// collection's own (`acorn-content-section[slot="__collection-header"]`, a light-DOM child assigned to a named slot),
// `data-acorn-assignment-header` is gone, `data-acorn-assignment-header-actions` and the `h3` remain, and a status
// other than "ready" now covers the assigned rows with the collection's result panel.

/** Moves focus to the assignment's title (the component makes it focusable for the same purpose). */
export function focusAssignmentTitle(root: HTMLElement | null | undefined) {
  root?.querySelector<HTMLElement>("h3")?.focus({ preventScroll: true });
}
/** Dismiss through the native close button so ResourceAssignment also clears its open-picker state. */
export function closeAssignmentPicker(root: HTMLElement | null | undefined) {
  root?.querySelector<HTMLButtonElement>("acorn-drawer[open] [data-acorn-drawer-close]")?.click();
}
export interface AssignmentHostSlots {
  /** Beside the component's Add button, before it. */
  actions: HTMLElement;
  /** Between the component's title and description and its search and list. */
  notices: HTMLElement;
}
/**
 * Two places inside the component for host content. It has no slot beside Add and none between its header
 * and its list, so a host element is added at each spot once and the caller teleports into them.
 */
export function assignmentHostSlots(root: HTMLElement | null | undefined): AssignmentHostSlots | null {
  const header = root?.querySelector<HTMLElement>("acorn-collection > [slot='__collection-header']"), headerActions = root?.querySelector<HTMLElement>("[data-acorn-assignment-header-actions]");
  if (!header?.parentElement || !headerActions) return null;
  // 0.85: the collection keeps its own action first in its actions stack, so the host element goes inside the Add
  // controls' own box, before Add. That box is a plain block in 0.85; agents.css lays it out as a row when it holds this element.
  let actions = headerActions.querySelector<HTMLElement>(":scope > [data-p12-assignment-actions]");
  // Both start hidden: an empty host element would still take a gap in the component's layout. The caller shows one while it has content.
  if (!actions) { actions = document.createElement("div");actions.dataset.p12AssignmentActions = "";actions.hidden = true;headerActions.prepend(actions); }
  let notices = header.parentElement.querySelector<HTMLElement>(":scope > [data-p12-assignment-notices]");
  if (!notices) { notices = document.createElement("div");notices.dataset.p12AssignmentNotices = "";notices.hidden = true;notices.slot = header.slot;header.after(notices); }
  return { actions, notices };
}

type CollectionValue = { result?: { state: string } } | null;
const keeping = new WeakSet<Element>();
/**
 * Keeps the assigned rows in view while the host reports a status other than "ready".
 *
 * The host passes "loading" while a save is running and "error" while the saved state is unknown, because that is
 * the component's own way to disable Add, the picker and every Remove. Since 0.85.0 the component also hands that
 * status to its collection, which replaces the rows with a loading or error panel: every immediate save would blank
 * the list, and a refused or unconfirmed change could not be read against the rows it concerns. The component has
 * no status that disables without covering, so the collection inside it is given "ready" whenever there are rows
 * to show. Its controls stay disabled and its picker keeps the status message: only the cover is left out.
 */
export function keepAssignedRowsInView(root: HTMLElement | null | undefined) {
  const collection = root?.querySelector<HTMLElement & { value: CollectionValue }>("acorn-collection");
  if (!collection || keeping.has(collection)) return;
  let owner: object | null = Object.getPrototypeOf(collection), accessor: PropertyDescriptor | undefined;
  while (owner && !(accessor = Object.getOwnPropertyDescriptor(owner, "value"))) owner = Object.getPrototypeOf(owner);
  if (!accessor?.get || !accessor.set) return;
  const { get, set } = accessor;
  keeping.add(collection);
  Object.defineProperty(collection, "value", {
    configurable: true, enumerable: true,
    get() { return get.call(this); },
    set(next: CollectionValue) {
      const covered = next?.result && (next.result.state === "loading" || next.result.state === "error");
      const rows = covered && [...collection.querySelectorAll<HTMLElement>("tbody > tr")].some(row => !row.hidden);
      set.call(this, rows ? { ...next, result: { state: "ready" } } : next);
    },
  });
  // The component painted once before this was installed: hand its collection the same value again, through the rule above.
  const painted = get.call(collection) as CollectionValue;
  if (painted) collection.value = painted;
}
