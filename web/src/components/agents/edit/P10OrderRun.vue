<script setup lang="ts">
// P10 · One run of the prompt order: blocks of one lane and slot that can be reordered among
// themselves. Acorn ReorderableList owns the rows, Move up / Move down, the drag handle, the drop
// target and the announcements; the builder decides every move (`move`) and holds the order.
// The list has no slot for a row action (an Acorn gap), so these rows carry none: a reorderable
// block's details are opened from the library, which lists every such block.
import { computed, nextTick, ref } from "vue";
import { AcornReorderableList } from "@esconsulting-io/acorn-ui-vue";
import type { AcornReorderableListRef } from "@esconsulting-io/acorn-ui-vue";
import type { ReorderableListItem, ReorderableListMoveRequestDetail } from "@esconsulting-io/acorn-ui-elements";

const props = defineProps<{
  /** The accessible name of the ordered list. */
  label: string;
  blocks: readonly { id: string; label: string; description?: string }[];
  disabled: boolean;
  /** Apply a new order of this run. False when it was not taken. */
  move(run: readonly string[], order: readonly string[]): boolean;
}>();
/**
 * The list announces every order the app gives it, the first one included (the Vue binding assigns
 * `items` after the element is connected), and a formatter cannot return nothing. So that line says
 * something true whenever it shows: how many blocks this group holds.
 */
const messages = { replaced: ({ total }: { total: number }) => total === 1 ? "1 block in this group." : `${total} blocks in this group.` };
const list = ref<AcornReorderableListRef | null>(null);
/**
 * The binding assigns `items` before `messages`, and the list announces the first items it is given.
 * So the messages are set on the element as soon as it exists (P06 found the same and does the same).
 */
function bind(instance: unknown) {
  list.value = instance as AcornReorderableListRef | null;
  const element = list.value?.element;
  if (element && element.messages.replaced !== messages.replaced) element.messages = messages;
}
/**
 * The items the list is given. The same array is kept while its content is the same: the list treats
 * every assignment as a newer order from the app and announces it, which a re-render must not cause.
 */
let kept: readonly ReorderableListItem[] = [];
const items = computed(() => {
  const next = props.blocks.map(({ id, label, description }) => ({ id, label, description }));
  if (next.length !== kept.length || next.some((item, index) => item.id !== kept[index].id || item.label !== kept[index].label || item.description !== kept[index].description)) kept = next;
  return kept;
});
function requested(event: CustomEvent<ReorderableListMoveRequestDetail>) {
  const element = list.value?.element, detail = event.detail;
  if (!element || event.target !== element) return;
  const run = items.value.map(item => item.id), byId = new Map(items.value.map(item => [item.id, item]));
  const accepted = detail.order.map(blockId => byId.get(blockId)).filter((item): item is ReorderableListItem => item !== undefined);
  // The builder decides: a move it does not take (a save is running) leaves the order as it was.
  if (accepted.length !== run.length || !props.move(run, detail.order)) { element.resolveMove(detail.requestId, { status: "rejected" });return; }
  kept = accepted;
  element.resolveMove(detail.requestId, { status: "accepted", items: accepted });
  // The row has moved, and with it the control that was pressed. Where the order scrolls inside itself, it
  // is brought back into view, so repeated moves by keyboard never carry focus out of sight.
  void nextTick(() => requestAnimationFrame(() => { if (element.contains(document.activeElement)) document.activeElement?.scrollIntoView({ block: "nearest" }); }));
}
</script>

<template>
  <AcornReorderableList :ref="bind" :items="items" :label="label" :disabled="disabled" :messages="messages" drag-enabled @reorderable-list-move-request="requested" />
</template>
