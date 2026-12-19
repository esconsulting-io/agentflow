<script setup lang="ts">
// P06 · The included blocks of one slot, in order. Owner: the P06 scene session.
// A block changes places only with the blocks of its own slot (lib/agents/instructions.ts), so each
// slot is its own Acorn ReorderableList: a move out of it cannot be asked for. The list asks, the
// parent decides (`allow`), and the accepted order is handed back with `moved`.
import { shallowRef, watch } from "vue";
import { AcornReorderableList } from "@esconsulting-io/acorn-ui-vue";
import type { AcornReorderableListRef } from "@esconsulting-io/acorn-ui-vue";

const props = defineProps<{ label: string; items: readonly { id: string; label: string }[]; disabled: boolean; allow: (order: readonly string[]) => boolean }>();
const emit = defineEmits<{ moved: [order: string[]] }>();

const list = shallowRef<AcornReorderableListRef | null>(null);
/**
 * The list states this under its rows whenever the app assigns its items (on first showing and after a
 * block is included or removed), so it says what is true then: how many blocks this part holds.
 */
const messages = { replaced: ({ total }: { total: number }) => total === 1 ? "1 block in this part of the prompt." : `${total} blocks in this part of the prompt.` };
/**
 * Acorn's Vue binding assigns `items` once the element is connected, which the element reports as a
 * replacement ("Items updated by the app…"), and assigns `messages` only after that. Setting the
 * messages on the element as soon as it exists makes that first statement ours (README, Acorn gaps).
 */
function bind(instance: unknown) {
  list.value = instance as AcornReorderableListRef | null;
  if (list.value?.element) list.value.element.messages = messages;
}
const copy = () => props.items.map(item => ({ id: item.id, label: item.label }));
/** Assigned only when the accepted order or a label changes: every assignment retires a pending move. */
const shown = shallowRef(copy());
watch(() => JSON.stringify(props.items), signature => { if (signature !== JSON.stringify(shown.value)) shown.value = copy(); });
function moveRequested(event: CustomEvent<{ requestId: string; itemId: string; order: readonly string[] }>) {
  const element = list.value?.element, { requestId, itemId, order } = event.detail;
  if (!element) return;
  if (props.disabled || !props.allow(order)) {
    element.resolveMove(requestId, { status: "rejected", message: `${props.items.find(item => item.id === itemId)?.label ?? "This block"} can’t move there. It stays with the blocks from the same part of the prompt.` });
    return;
  }
  const accepted = order.map(id => ({ id, label: props.items.find(item => item.id === id)?.label ?? "Prompt block" }));
  // The component already holds the accepted order: recording it here keeps the watcher from assigning it again.
  shown.value = accepted;
  element.resolveMove(requestId, { status: "accepted", items: accepted });
  emit("moved", [...order]);
}
</script>

<template>
  <AcornReorderableList :ref="bind" :label="label" :messages="messages" :items="shown" :disabled="disabled" drag-enabled @reorderable-list-move-request="moveRequested" />
</template>
