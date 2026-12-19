// P11 · New or edited prompt block: the state its always-mounted parts share. Owner: the P11 scene session.
//
// The new-block form is an independent draft: nothing of it is in the edit session until Add to
// prompt stages a `create` mutation in P10's slice ("builder.composition"). So the page's Save
// changes, Cancel and leave dialog know nothing of an open form; while it is open it is modal, and a
// form with input is asked about before it is dropped.
import { markRaw, reactive, shallowRef, watch, nextTick } from "vue";
import type { Ref } from "vue";
import { emptyNewBlock } from "../../../lib/agents/prompt-builder";
import type { AgentSceneContext } from "../scene-context";

export const newBlockFormId = "p11-new-block";
/** Where P10 leaves room for P11: "Create block" in the block library, and the text field in the block's details Panel. */
export const createSlotId = "p10-block-create", editorSlotId = "p10-block-editor";
const freshState = () => ({
  /** The form is open. */
  open: false,
  closing: null as Promise<unknown> | null,
  form: emptyNewBlock(),
  /** Advanced execution settings is expanded. Collapsing keeps Placement and Resolution as they are. */
  advancedOpen: false,
  /** Add to prompt was refused once: from then on each field is judged as it is typed in. */
  attempted: false,
  /** "Discard new block?" is asking. */
  confirm: false,
  /** Why the draft takes no more blocks, when Add to prompt found that. */
  refused: "",
  /** The block Add to prompt staged last, and the draft it left: said until the draft changes again. */
  added: null as { text: string; draft: string } | null,
  /** The staged block "Discard new block?" is asking about. */
  discard: null as { id: string; label: string } | null,
  /** "Create block": where focus returns when the form closes. */
  opener: null as HTMLElement | null,
});
export type NewBlockState = ReturnType<typeof freshState>;
export function newBlockState(scene: Pick<AgentSceneContext, "state">) { return scene.state("p11.block", () => reactive(freshState())); }
/** Close the form and clear it. The next opening is a fresh form. */
export function closeNewBlock(state: NewBlockState, keep: Partial<Pick<NewBlockState, "added">> = {}) {
  const opener = state.opener;
  Object.assign(state, freshState(), { opener: opener ? markRaw(opener) : null, added: null }, keep);
}

/**
 * An element another scene renders for this one, found by its ID while `expected` says it should be
 * there. It is let go before its owner removes it, and looked up again when the owner replaced it
 * (`changed` is anything that may have re-rendered the owner).
 */
export function useSlotElement(id: string, expected: () => boolean, changed: () => unknown): Ref<HTMLElement | null> {
  const element = shallowRef<HTMLElement | null>(null);
  let run = 0;
  async function locate() {
    const mine = ++run;
    for (let attempt = 0; attempt < 30 && mine === run; attempt++) {
      await nextTick();
      if (mine !== run) return;
      const found = document.getElementById(id);
      if (found) { element.value = found;return; }
      await new Promise(resolve => requestAnimationFrame(resolve));
    }
  }
  watch(expected, now => { if (now) void locate();else { run++;element.value = null; } }, { immediate: true, flush: "pre" });
  watch(changed, () => { if (expected() && element.value && !element.value.isConnected) { element.value = null;void locate(); } }, { flush: "post" });
  return element;
}
