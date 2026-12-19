// The agent instructions field grows with its text. One helper for the saved agent's field
// (edit/P09Instructions.vue) and the creation field (create/P06CreationInstructions.vue).
import { computed, onScopeDispose, ref, watch } from "vue";

/**
 * `field` is the textarea's template ref; `rows` is its row count: from 12 up to the most that fits,
 * which is 40, or 70% of the viewport's height (50% under 768px wide), never under 12. `active` is
 * false for a mount that never shows the field: it then listens to nothing.
 */
export function useGrowingRows(text: () => string, active: boolean) {
  const field = ref<HTMLTextAreaElement | null>(null), columns = ref(100), tallest = ref(40);
  watch(field, (element, _previous, onCleanup) => {
    if (!element) return;
    const fit = () => { if (element.clientWidth > 0) columns.value = Math.max(20, Math.floor(element.clientWidth / 7.5)); };
    const observer = new ResizeObserver(fit);
    fit();observer.observe(element);onCleanup(() => observer.disconnect());
  });
  const fitViewport = () => { const line = field.value ? parseFloat(getComputedStyle(field.value).lineHeight) : NaN, share = window.innerWidth >= 768 ? 0.7 : 0.5;tallest.value = Math.min(40, Math.max(12, Math.floor(window.innerHeight * share / (line > 0 ? line : 20)))); };
  if (active) { window.addEventListener("resize", fitViewport);onScopeDispose(() => window.removeEventListener("resize", fitViewport));watch(field, fitViewport); }
  const rows = computed(() => Math.min(tallest.value, Math.max(12, 1 + text().split("\n").reduce((count, line) => count + Math.max(1, Math.ceil(line.length / columns.value)), 0))));
  return { field, rows };
}
