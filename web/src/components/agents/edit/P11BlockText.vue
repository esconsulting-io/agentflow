<script setup lang="ts">
// P11 · The text of an included block that can be edited, in its details Panel (P10BlockPanel.vue
// leaves `#p10-block-editor` for it, in the place of the read-only source).
// Typing changes the draft: a saved block gets a staged `update`, a block that is only staged keeps
// its `create` with the new text, and the saved text typed back leaves nothing staged. The page's
// Save changes sends it with the prompt. Text Core would refuse is said here as it is typed, and
// the builder's pre-save check refuses the Save before anything is written. What only Core can judge
// (a template the page could not be sure about) is said here too, from Core's own refusal of the save.
// A block that is not saved yet can be discarded from here, after a question.
import { computed, ref, useId } from "vue";
import { AcornButton, AcornForm, AcornFormField, AcornTextArea } from "@es-agentflow/acorn-ui-vue";
import { AcornText } from "../../AcornTypography";
import { blockTextProblem, promptBuilderMessages, refusedTextReason, stageBlockText } from "../../../lib/agents/prompt-builder";
import { usePromptBuilder } from "./P10BuilderState";
import { newBlockState } from "./P11BlockState";

const props = defineProps<{ blockId: string }>();
const builder = usePromptBuilder();
const { scene, ui, edit, byId, draft, busy } = builder;
const state = newBlockState(scene);
const id = useId();
const block = computed(() => byId.value.get(props.blockId) ?? null);
const inputs = computed(() => ui.value.snapshot?.availableInputs ?? []);
const text = computed(() => block.value?.body ?? "");
/** The text differs from the saved block's, or the block is not saved yet: only then is it this draft's to judge. */
const staged = computed(() => draft.value?.mutations.some(mutation => mutation.block_id === props.blockId) === true);
/** AgentFlow refused the last Save for this block's text: said while the field still holds that text. */
const refused = computed(() => { const outcome = edit.value.lastOutcome;return outcome?.status === "rejected" ? refusedTextReason(outcome.error, props.blockId, text.value) : ""; });
const problem = computed(() => block.value && staged.value ? blockTextProblem(text.value, block.value.type, inputs.value) ?? refused.value : "");
function askDiscard() { if (block.value?.staged && !busy.value) state.value.discard = { id: block.value.id, label: block.value.label }; }
/** One save carries a limited number of staged changes: the reason this one was not taken. */
const full = ref(false);
const values = computed(() => block.value?.type === "dynamic" && inputs.value.length ? inputs.value.map(input => input.placeholder).join(", ") : "");
function typed(event: Event) {
  const field = event.target as HTMLTextAreaElement, current = draft.value;
  if (!current || !ui.value.snapshot || !block.value) return;
  const next = stageBlockText(current, props.blockId, field.value, ui.value.snapshot.blocks);
  full.value = next === null;
  // Not taken (a save is running, or the draft is full): the field shows the draft, which is what a save would send.
  if (next === null || next !== current && !builder.change(next)) field.value = text.value;
}
</script>

<template>
  <AcornForm v-if="block" layout="vertical" control-size="sm">
    <form class="p11-text" novalidate @submit.prevent>
      <AcornTextArea>
        <!-- A block that is not saved yet already says so above (P10's "New block" line). -->
        <AcornFormField label="Prompt text (required)" :help-text="block.staged ? '' : 'Saved with the prompt when you save changes.'" :error-message="problem">
          <textarea :id="`${id}-text`" rows="8" autocomplete="off" required :value="text" :disabled="busy" :aria-invalid="problem ? 'true' : undefined" @input="typed" />
        </AcornFormField>
      </AcornTextArea>
      <AcornText v-if="values" size="sm" tone="secondary"><p>Available values: {{ values }}</p></AcornText>
      <div role="status"><AcornText v-if="full" size="sm"><p>{{ promptBuilderMessages.staged }}</p></AcornText></div>
      <!-- A block that was never saved can be dropped on its own; a saved block is only ever left out. -->
      <div v-if="block.staged" class="p11-row"><AcornButton variant="ghost" size="sm"><button type="button" :disabled="busy" aria-haspopup="dialog" @click="askDiscard">Discard new block</button></AcornButton></div>
    </form>
  </AcornForm>
</template>

<style scoped>
/* Arrangement only. */
.p11-text { display: grid; gap: var(--acorn-space-sm); min-inline-size: 0; }
.p11-text > [role="status"]:empty { display: none; }
.p11-row { display: flex; min-inline-size: 0; }
</style>
