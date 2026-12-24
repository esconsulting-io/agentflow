<script setup lang="ts">
// P11 · The new-block form: a modal Drawer with two actions, Cancel and Add to prompt.
// It is its own draft. Add to prompt checks the ID and the text, then stages a `create` mutation and
// includes the block in P10's composition draft; nothing is written until the page is saved.
// Cancel, Escape and the Drawer's own dismissal are one request: an untouched form closes, one with
// input asks "Discard new block?" first.
import { computed, nextTick, ref, watch } from "vue";
import { AcornBox, AcornButton, AcornConfirmationDialog, AcornDisclosure, AcornForm, AcornFormField, AcornInlineAlert, AcornInput, AcornList, AcornRadio, AcornRadioGroup, AcornStack, AcornTextArea } from "@es-agentflow/acorn-ui-vue";
import type { ConfirmationDialogActionDetail, DisclosureToggleDetail } from "@es-agentflow/acorn-ui-elements";
import { AcornHeading, AcornText } from "../../AcornTypography";
import CreateDrawer from "../../CreateDrawer.vue";
import CreateFormSections from "../../CreateFormSections.vue";
import { blockLimits, blockMessages, builderBlocks, newBlockDirty, newBlockProblems, stageNewBlock, withBlockMode, withBlockPlacement, withBlockScope, withBlockType } from "../../../lib/agents/prompt-builder";
import type { NewBlockForm } from "../../../lib/agents/prompt-builder";
import { focusConfirmationCancel, settleToolsFocus, toolsActiveElement } from "../../../lib/tools-focus";
import { usePromptBuilder } from "./P10BuilderState";
import { closeNewBlock, newBlockFormId, newBlockState } from "./P11BlockState";

const builder = usePromptBuilder();
const { scene, ui, blocks, draft } = builder;
const state = newBlockState(scene);
const form = computed(() => state.value.form);
const dynamic = computed(() => form.value.type === "dynamic");
const inputs = computed(() => ui.value.snapshot?.availableInputs ?? []);
/** Every ID the draft knows: the library's, the required blocks', and the blocks staged in this draft. */
const taken = computed(() => blocks.value.map(block => block.id));
const problems = computed(() => newBlockProblems(form.value, taken.value, inputs.value));
/** Shown from the first refused Add on, and kept current while the user fixes it. */
const shown = computed(() => state.value.attempted ? problems.value : { id: null, body: null });
/** A value the template may not use is said with where the usable ones are. */
const textError = computed(() => { const problem = shown.value.body;return problem && inputs.value.length && problem.endsWith("isn’t an available value.") ? `${problem} Use one of the values listed below.` : problem ?? ""; });
const textHelp = computed(() => !dynamic.value ? "The same text is used throughout the conversation." : inputs.value.length ? `Insert a runtime value with its placeholder, for example ${inputs.value[0].placeholder}.` : "Enter a dynamic prompt template.");
const scopeHelp = computed(() => form.value.scope === "turn" ? "Added alongside each new user message." : "Added as context when the conversation starts.");

const confirmation = ref<InstanceType<typeof AcornConfirmationDialog> | null>(null);
const confirmationOpener = ref<HTMLElement | null>(null);
const headingId = `${newBlockFormId}-title`;
const idInput = ref<HTMLInputElement | null>(null), textInput = ref<HTMLTextAreaElement | null>(null);
watch(() => state.value.open, open => {
  if (!open) return;
  const input = idInput.value;
  const surface = input?.closest<HTMLElement>("[data-acorn-drawer-content]");
  void settleToolsFocus(input, true, () => state.value.open, [surface]);
}, { flush: "post" });
const refusal = ref<HTMLElement | null>(null);
function edit(next: NewBlockForm) {
  const current = state.value;
  // The advanced choices go when their block type or scope does; shown again, they start closed.
  if (next.type !== "dynamic" || next.scope !== "conversation") current.advancedOpen = false;
  current.form = next;current.refused = "";
}
const set = <Key extends "id" | "description" | "body">(key: Key, event: Event) => edit({ ...form.value, [key]: (event.target as HTMLInputElement | HTMLTextAreaElement).value });
const advanced = ref<InstanceType<typeof AcornDisclosure> | null>(null);
/** Opened at the foot of the form, the settings would be below the fold: they are brought into view. */
function toggled(event: CustomEvent<DisclosureToggleDetail>) {
  state.value.advancedOpen = event.detail.open;
  if (event.detail.open) void nextTick(() => advanced.value?.element?.scrollIntoView({ block: "nearest" }));
}
/** Focus goes back to "Create block" once the form has gone. */
async function close(keep: Parameters<typeof closeNewBlock>[1] = {}) {
  const current = state.value, opener = current.opener;
  const surface = idInput.value?.closest("[data-acorn-drawer-content]");
  closeNewBlock(current, keep);
  const closing = nextTick().then(async () => {
    await new Promise(resolve => requestAnimationFrame(resolve));
    await Promise.allSettled(surface?.getAnimations().map(animation => animation.finished) ?? []);
  });
  current.closing = closing;
  await nextTick();
  if (opener?.isConnected && (!document.activeElement || document.activeElement === document.body || !document.activeElement.isConnected || document.activeElement.closest("acorn-drawer, acorn-confirmation-dialog"))) opener.focus({ preventScroll: true });
  await closing;
  if (current.closing === closing) current.closing = null;
}
/** Cancel, Escape and the Drawer's dismissal. A form with input asks before it is dropped. */
function requestClose() {
  const current = state.value;
  if (!current.open || current.confirm) return;
  if (newBlockDirty(current.form)) {
    confirmationOpener.value = toolsActiveElement();
    current.confirm = true;
  } else void close();
}
function decided(event: CustomEvent<ConfirmationDialogActionDetail>) {
  if (event.target !== confirmation.value?.element) return;
  state.value.confirm = false;
  if (event.detail.action === "confirm") void close();
  else void settleToolsFocus(confirmationOpener.value, true, () => state.value.open && !state.value.confirm, [toolsActiveElement()]);
}
function refuse(message: string) {
  state.value.refused = message;
  void nextTick(() => refusal.value?.scrollIntoView({ block: "nearest" }));
}
function add() {
  const current = state.value, composition = draft.value, snapshot = ui.value.snapshot;
  if (!current.open || !composition || !snapshot) return;
  const found = problems.value;
  if (found.id || found.body) {
    current.attempted = true;
    // The first field that needs fixing takes focus, in view.
    void nextTick(() => { const field = found.id ? idInput.value : textInput.value;field?.scrollIntoView({ block: "nearest" });field?.focus({ preventScroll: true }); });
    return;
  }
  const result = stageNewBlock(composition, current.form, snapshot.blocks);
  // The draft takes no more: the form stays, with the reason.
  if (result.refused !== null) { refuse(result.refused);return; }
  // Not reachable from the page (the form is modal, and "Create block" waits while the builder is busy); the draft decides all the same.
  if (!builder.change(result.draft)) { refuse("Prompt Builder is busy. Try again in a moment.");return; }
  const name = builderBlocks(snapshot, result.draft).find(block => block.id === current.form.id)?.label ?? "The block";
  void close({ added: { text: `${name} was added to the prompt.`, draft: JSON.stringify([result.draft.blockIds, result.draft.mutations]) } });
}
</script>

<template>
  <CreateDrawer :open="state.open" title="New prompt block" :heading-id="headingId" :form-id="newBlockFormId" submit-label="Add to prompt"
    :initial-focus="idInput" :return-focus="state.opener" @close="requestClose">
    <AcornForm layout="vertical" control-size="sm">
      <form :id="newBlockFormId" :aria-labelledby="headingId" novalidate @submit.prevent="add">
        <CreateFormSections compact>
          <AcornStack>
            <AcornText size="sm" tone="secondary"><p data-acorn-drawer-description>The block is saved when you save the prompt.</p></AcornText>
            <AcornInput><AcornFormField label="Block ID (required)" :help-text="blockMessages.idHelp" :error-message="shown.id ?? ''">
              <input id="p11-block-id" ref="idInput" type="text" autocomplete="off" autocapitalize="off" spellcheck="false" required :maxlength="blockLimits.id" :aria-invalid="shown.id ? 'true' : undefined" :value="form.id" @input="set('id', $event)">
            </AcornFormField></AcornInput>

            <AcornRadioGroup orientation="horizontal">
              <fieldset>
                <legend><AcornText size="sm"><span>Block type</span></AcornText></legend>
                <div data-acorn-radio-options>
                  <AcornRadio><label><input type="radio" name="p11-block-type" value="static" :checked="!dynamic" @change="edit(withBlockType(form, 'static'))"><span>Fixed text</span></label></AcornRadio>
                  <AcornRadio><label><input type="radio" name="p11-block-type" value="dynamic" :checked="dynamic" @change="edit(withBlockType(form, 'dynamic'))"><span>Dynamic template</span></label></AcornRadio>
                </div>
              </fieldset>
            </AcornRadioGroup>

            <AcornInput><AcornFormField label="Description" help-text="Optional. Shown in the block library.">
              <input id="p11-block-description" type="text" autocomplete="off" :maxlength="blockLimits.description" :value="form.description" @input="set('description', $event)">
            </AcornFormField></AcornInput>
          </AcornStack>

          <AcornStack>
            <AcornTextArea><AcornFormField label="Prompt text (required)" :help-text="textHelp" :error-message="textError">
              <textarea id="p11-block-text" ref="textInput" rows="8" autocomplete="off" required :aria-invalid="shown.body ? 'true' : undefined" :value="form.body" @input="set('body', $event)" />
            </AcornFormField></AcornTextArea>

            <div v-if="dynamic && inputs.length" class="p11-values">
              <AcornText size="sm"><span id="p11-values-label">Available values</span></AcornText>
              <AcornList>
                <ul aria-labelledby="p11-values-label" class="p11-value-list">
                  <li v-for="input in inputs" :key="input.name" class="p11-value"><AcornText size="sm"><span>{{ input.placeholder }}</span></AcornText><AcornText size="sm" tone="secondary"><span>{{ input.description }}</span></AcornText></li>
                </ul>
              </AcornList>
            </div>

            <template v-if="dynamic">
              <div class="p11-choice">
              <AcornRadioGroup orientation="horizontal">
                <fieldset aria-describedby="p11-scope-help">
                  <legend><AcornText size="sm"><span>Applies to</span></AcornText></legend>
                  <div data-acorn-radio-options>
                    <AcornRadio><label><input type="radio" name="p11-block-scope" value="conversation" :checked="form.scope === 'conversation'" @change="edit(withBlockScope(form, 'conversation'))"><span>Conversation context</span></label></AcornRadio>
                    <AcornRadio><label><input type="radio" name="p11-block-scope" value="turn" :checked="form.scope === 'turn'" @change="edit(withBlockScope(form, 'turn'))"><span>Every user turn</span></label></AcornRadio>
                  </div>
                </fieldset>
              </AcornRadioGroup>
              <AcornText size="sm" tone="secondary"><p id="p11-scope-help">{{ scopeHelp }}</p></AcornText>
              </div>

              <AcornDisclosure v-if="form.scope === 'conversation'" ref="advanced" label="Advanced execution settings" size="sm" content-gap="--acorn-space-md" :open="state.advancedOpen" @disclosure-toggle="toggled">
                <AcornStack>
                  <div class="p11-choice">
                  <AcornRadioGroup orientation="horizontal">
                    <fieldset aria-describedby="p11-placement-help">
                      <legend><AcornText size="sm"><span>Placement</span></AcornText></legend>
                      <div data-acorn-radio-options>
                        <AcornRadio><label><input type="radio" name="p11-block-placement" value="system" :checked="form.message === 'system'" @change="edit(withBlockPlacement(form, 'system'))"><span>System context</span></label></AcornRadio>
                        <AcornRadio><label><input type="radio" name="p11-block-placement" value="user" :checked="form.message === 'user'" @change="edit(withBlockPlacement(form, 'user'))"><span>User-turn context</span></label></AcornRadio>
                      </div>
                    </fieldset>
                  </AcornRadioGroup>
                  <AcornText size="sm" tone="secondary"><p id="p11-placement-help">Sent with the system prompt, or with the user’s message.</p></AcornText>
                  </div>
                  <div class="p11-choice">
                  <AcornRadioGroup orientation="horizontal">
                    <fieldset aria-describedby="p11-resolution-help">
                      <legend><AcornText size="sm"><span>Resolution</span></AcornText></legend>
                      <div data-acorn-radio-options>
                        <AcornRadio><label><input type="radio" name="p11-block-resolution" value="cached" :checked="form.mode === 'cached'" @change="edit(withBlockMode(form, 'cached'))"><span>Cached</span></label></AcornRadio>
                        <AcornRadio><label><input type="radio" name="p11-block-resolution" value="real_time" :checked="form.mode === 'real_time'" @change="edit(withBlockMode(form, 'real_time'))"><span>Real time</span></label></AcornRadio>
                      </div>
                    </fieldset>
                  </AcornRadioGroup>
                  <AcornText size="sm" tone="secondary"><p id="p11-resolution-help">Cached reuses the resolved text. Real time resolves it again for every message.</p></AcornText>
                  </div>
                </AcornStack>
              </AcornDisclosure>
            </template>

            <AcornInlineAlert v-if="state.refused" tone="critical" announcement="assertive"><div ref="refusal" data-acorn-inline-alert-message><p>{{ state.refused }}</p></div></AcornInlineAlert>
          </AcornStack>
        </CreateFormSections>
      </form>
    </AcornForm>
  </CreateDrawer>

  <AcornConfirmationDialog ref="confirmation" :open="state.confirm" :final-focus-element="confirmationOpener" @confirmation-action="decided">
    <section data-acorn-confirmation-dialog-content class="agents-dialog" @focus="focusConfirmationCancel">
      <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Discard new block?</h2></AcornHeading></header>
      <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>The block details you entered will be discarded.</p></AcornText></AcornBox></div>
      <footer class="agents-dialog-actions">
        <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Keep editing</button></AcornButton>
        <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Discard block</button></AcornButton>
      </footer>
    </section>
  </AcornConfirmationDialog>
</template>

<style scoped>
/* Arrangement only. */
/* A group of choices and the line that explains the chosen one read as one field. */
.p11-choice { display: grid; gap: var(--acorn-space-xs); min-inline-size: 0; }
.p11-values { display: grid; gap: var(--acorn-space-xs); min-inline-size: 0; }
.p11-value-list { display: grid; gap: var(--acorn-space-xs); }
/* A value's placeholder beside what it is where there is room for both; above it in a narrow form. */
.p11-value { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 12rem), 1fr)); gap: 0 var(--acorn-space-sm); align-items: baseline; min-inline-size: 0; overflow-wrap: anywhere; }
</style>
