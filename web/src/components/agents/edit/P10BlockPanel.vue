<script setup lang="ts">
// It shows what the block is, where it applies and its source, and holds the block's own actions:
// add to or remove from the prompt, and duplicate. Removing asks first (the confirmation is in the
// `overlays` mount). Editing a block's text is P11's: for a selected block whose text can be edited,
// `#p10-block-editor` is left empty for it. A block that is not included shows its text as source; when
// that text is not saved yet (a new block, or a staged edit) the Panel says so, and a new block can be
// discarded from here too (P11 asks first).
import { computed, nextTick, ref, watch } from "vue";
import { AcornBadge, AcornBox, AcornButton, AcornInformationList, AcornInlineAlert, AcornPanel, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import { builderLanes, refusedTextReason } from "../../../lib/agents/prompt-builder";
import { openedBlock, usePromptBuilder } from "./P10BuilderState";
import { newBlockState } from "./P11BlockState";

const builder = usePromptBuilder();
defineProps<{ compact: boolean }>();
defineEmits<{ close: [] }>();
const { scene, ui, edit, byId, selected, busy, ready } = builder;
const block = computed(() => { const id = openedBlock(scene);return id === null ? null : byId.value.get(id) ?? null; });
const heading = ref<HTMLElement | null>(null);
watch(() => block.value?.id, async id => {
  await nextTick();
  if (id === block.value?.id) heading.value?.focus({ preventScroll: true });
}, { immediate: true, flush: "post" });
const included = computed(() => block.value !== null && selected.value.has(block.value.id));
const facts = computed(() => {
  const value = block.value;
  if (!value) return [];
  return [
    { term: "In this prompt", value: included.value ? "Included" : value.canRemove ? "Not included" : "Always included" },
    { term: "Applies to", value: builderLanes.find(lane => lane.value === value.lane)?.label ?? builderLanes[0].label },
    { term: "Type", value: value.type === "dynamic" ? "Dynamic" : "Fixed text" },
  ];
});
const note = ref<HTMLElement | null>(null);
// Brought into view when it appears: the Panel can be scrolled past its buttons.
watch(note, element => { element?.scrollIntoView({ block: "nearest" }); }, { flush: "post" });
/**
 * AgentFlow refused the last Save for this block's text, and the block is left out, so it has no
 * field to say it on (P11's field says it for an included block): the reason is said here, with the
 * way to the field.
 */
const refused = computed(() => {
  const value = block.value, outcome = edit.value.lastOutcome;
  return value && !included.value && outcome?.status === "rejected" ? refusedTextReason(outcome.error, value.id, value.body) : "";
});
const canToggle = computed(() => block.value?.canRemove === true && ready.value);
const canDuplicate = computed(() => block.value?.canDuplicate === true && included.value && ready.value);
/** A new block that is left out has no text field to discard it from (P11's is for an included block): the same question is asked from here. */
const canDiscard = computed(() => block.value?.staged === true && !included.value && ready.value);
const drafts = newBlockState(scene);
function askDiscard() { const value = block.value;if (value?.staged && !busy.value) drafts.value.discard = { id: value.id, label: value.label }; }
/** One button for both directions, so focus stays on it when the block is added or removed. */
function toggle() {
  const value = block.value;
  if (!value || busy.value) return;
  if (included.value) builder.askRemove(value.id);else builder.include(value.id, "details");
}
function duplicate(event: Event) {
  const value = block.value;
  if (!value || busy.value) return;
  const copy = builder.duplicate(value.id);
  // The Panel moves to the copy, so what was made is what is shown; closing it returns to where this one was opened from.
  if (copy !== null) builder.openBlock(copy, scene.companion.current.value?.returnFocus ?? event.currentTarget as HTMLElement);
}
</script>

<template>
  <AcornPanel v-if="block" id="prompt-block-details" :label="`${block.label} details`"
    :dismiss-action="compact ? 'return' : 'close'" :dismiss-label="compact ? 'Back to Prompt Builder' : 'Close block details'"
    @panel-dismiss-request.stop="$emit('close')">
    <AcornHeading size="sm" slot="header"><h2 ref="heading" tabindex="-1">{{ block.label }}</h2></AcornHeading>
    <AcornBox>
      <AcornStack>
        <AcornText size="md" :tone="block.description ? undefined : 'secondary'"><p>{{ block.description || 'No description is available for this block.' }}</p></AcornText>
        <AcornInformationList>
          <dl :aria-label="`${block.label} facts`">
            <div v-for="fact in facts" :key="fact.term"><dt><AcornText size="md" tone="secondary"><span>{{ fact.term }}</span></AcornText></dt><dd><AcornText size="md"><span>{{ fact.value }}</span></AcornText></dd></div>
          </dl>
        </AcornInformationList>
        <div v-if="canToggle || canDuplicate || canDiscard" class="p10-actions">
          <AcornButton v-if="canToggle" variant="secondary" size="sm"><button type="button" :disabled="busy" @click="toggle">{{ included ? 'Remove from prompt' : 'Add to prompt' }}</button></AcornButton>
          <AcornButton v-if="canDuplicate" variant="secondary" size="sm"><button type="button" :disabled="busy" @click="duplicate">Duplicate</button></AcornButton>
          <AcornButton v-if="canDiscard" variant="ghost" size="sm"><button type="button" :disabled="busy" aria-haspopup="dialog" @click="askDiscard">Discard new block</button></AcornButton>
        </div>
        <!-- Why Add or Duplicate was not taken, under the buttons it was pressed on. -->
        <div v-if="ui.notice && ui.noticeAt?.place === 'details' && ui.noticeAt.blockId === block.id" ref="note" role="status"><AcornText size="sm"><p>{{ ui.notice }}</p></AcornText></div>
        <AcornText v-if="block.staged" size="sm" tone="secondary"><p>{{ included ? 'New block. It is saved with the prompt.' : 'Saving still creates this block, in the block library.' }}</p></AcornText>
        <AcornText v-if="block.instructions" size="sm" tone="secondary"><p>These are the agent’s own instructions. Edit or clear them in the Agent instructions field.</p></AcornText>
        <AcornText v-if="block.kind === 'runtime'" size="sm" tone="secondary"><p>This block is filled in when the agent runs. It has no source text.</p></AcornText>
        <template v-else>
          <!-- P11 renders its editor here, in the source's place, for a selected block whose text can be edited. -->
          <div v-if="block.kind === 'editable' && included && !block.instructions" id="p10-block-editor" class="p10-editor"></div>
          <template v-else>
            <AcornInlineAlert v-if="refused" tone="critical" announcement="polite" data-p10-refused>
              <div data-acorn-inline-alert-message><p>AgentFlow didn’t accept this text. {{ refused }} Add the block to the prompt to edit its text.</p></div>
            </AcornInlineAlert>
            <div v-if="block.body?.trim()" class="p10-source-section">
              <div class="p10-source-head"><AcornHeading size="sm"><h3>Source</h3></AcornHeading><AcornBadge v-if="block.edited" size="sm" tone="warning">Edited</AcornBadge></div>
              <!-- A staged edit of a block that is left out: what is shown is the draft, and Save changes keeps it. -->
              <AcornText v-if="block.edited" size="sm" tone="secondary"><p>This text has unsaved changes. Save changes keeps them, even though the block is not included.</p></AcornText>
              <div role="group" :aria-label="`${block.label} source`"><AcornText size="sm"><p class="p10-source">{{ block.body }}</p></AcornText></div>
            </div>
            <AcornText v-else size="sm" tone="secondary"><p>This block has no text.</p></AcornText>
            <AcornText v-if="block.kind === 'managed'" size="sm" tone="secondary"><p>Managed block. Its source can’t be edited.</p></AcornText>
          </template>
        </template>
      </AcornStack>
    </AcornBox>
  </AcornPanel>
</template>

<style scoped>
/* Arrangement only. */
.p10-actions { display: flex; flex-wrap: wrap; gap: var(--acorn-space-sm); min-inline-size: 0; }
.p10-editor:empty { display: none; }
.p10-source-section { display: grid; gap: var(--acorn-space-xs); min-inline-size: 0; }
.p10-source-head { display: flex; flex-wrap: wrap; align-items: center; gap: var(--acorn-space-xs) var(--acorn-space-sm); min-inline-size: 0; }
.p10-source { white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
