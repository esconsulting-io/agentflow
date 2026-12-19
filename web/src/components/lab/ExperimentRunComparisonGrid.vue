<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from "vue";

const grid = ref<HTMLElement | null>(null);
const regionSizes = new Map<string, number>();
let resize: ResizeObserver | undefined;
let mutation: MutationObserver | undefined;
let frame = 0;
let observed = new Set<HTMLElement>();

function alignRows() {
  const element = grid.value;
  if (!element || !resize) return;
  const contents = new Set(element.querySelectorAll<HTMLElement>("[data-experiment-row-content]"));
  for (const content of observed) if (!contents.has(content)) resize.unobserve(content);
  const sizes = new Map<string, number>();
  for (const content of contents) {
    if (!observed.has(content)) resize.observe(content);
    const region = content.parentElement?.dataset.experimentRow;
    if (region) sizes.set(region, Math.max(sizes.get(region) ?? 0, content.getBoundingClientRect().height));
  }
  observed = contents;
  for (const [region, size] of sizes) {
    if (regionSizes.get(region) === size) continue;
    regionSizes.set(region, size);
    element.style.setProperty(`--experiment-run-${region}-size`, `${size}px`);
  }
}

function scheduleAlignment() {
  if (frame) return;
  frame = requestAnimationFrame(() => {
    frame = 0;
    alignRows();
  });
}

onMounted(() => {
  if (!grid.value) return;
  resize = new ResizeObserver(scheduleAlignment);
  mutation = new MutationObserver(scheduleAlignment);
  mutation.observe(grid.value, { childList: true, subtree: true });
  alignRows();
});
onBeforeUnmount(() => {
  cancelAnimationFrame(frame);
  mutation?.disconnect();
  resize?.disconnect();
});
</script>

<template>
  <div ref="grid" class="experiment-turn-grid"><slot /></div>
</template>
