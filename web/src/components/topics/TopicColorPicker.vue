<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { AcornColorPicker } from "@esconsulting-io/acorn-ui-vue";
import { AcornText } from "../AcornTypography";
import { topicColorOptions } from "../../lib/conversation-topics";

const props = defineProps<{ id: string; color: string; disabled: boolean }>();
const emit = defineEmits<{ change: [color: string] }>();
const picker = ref<InstanceType<typeof AcornColorPicker> | null>(null);
const choices = computed(() => {
  const value = props.color.toUpperCase();
  return topicColorOptions.some(color => color.value === value)
    ? topicColorOptions : [...topicColorOptions, { value, label: "Saved color" }];
});
let tabStop: HTMLButtonElement | undefined;

function swatches() {
  return Array.from(picker.value?.element?.querySelectorAll<HTMLButtonElement>("button[data-acorn-color-choice]") ?? []);
}

function setTabStop(buttons: HTMLButtonElement[], target: HTMLButtonElement | undefined) {
  tabStop = target;
  for (const button of buttons) button.tabIndex = button === target ? 0 : -1;
}

watch(picker, (binding, _, onCleanup) => {
  const host = binding?.element;
  if (!host) return;
  tabStop = undefined;
  const sync = () => {
    const buttons = swatches();
    const current = tabStop && buttons.includes(tabStop) ? tabStop : undefined;
    setTabStop(buttons, current ?? buttons.find(button => button.getAttribute("aria-pressed") === "true") ?? buttons[0]);
  };
  const observer = new MutationObserver(sync);
  observer.observe(host, { childList: true, subtree: true });
  sync();
  onCleanup(() => observer.disconnect());
}, { flush: "post" });

function focusSwatch(event: FocusEvent) {
  const buttons = swatches();
  if (event.target instanceof HTMLButtonElement && buttons.includes(event.target)) setTabStop(buttons, event.target);
}

function moveFocus(event: KeyboardEvent) {
  const current = event.target;
  if (!(current instanceof HTMLButtonElement) || !current.matches("button[data-acorn-color-choice]") ||
      current.disabled || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  const buttons = swatches();
  const index = buttons.indexOf(current);
  const columns = buttons.filter(button => button.offsetTop === buttons[0]?.offsetTop).length;
  const forward = getComputedStyle(current).direction === "rtl" ? -1 : 1;
  let next: number;
  switch (event.key) {
    case "ArrowLeft": next = index - forward; break;
    case "ArrowRight": next = index + forward; break;
    case "ArrowUp": next = index - columns; break;
    case "ArrowDown": next = index + columns; break;
    case "Home": next = 0; break;
    case "End": next = buttons.length - 1; break;
    default: return;
  }
  event.preventDefault();
  buttons[next]?.focus();
}
</script>

<template>
  <AcornColorPicker ref="picker" mode="defined" :colors="choices" :value="color" controlled size="sm"
    @focusin="focusSwatch" @keydown="moveFocus"
    @color-picker-change-request="$event.detail.value && emit('change', $event.detail.value)">
    <label :for="id"><AcornText><span>Color</span></AcornText></label>
    <input :id="id" data-acorn-color-picker-control :disabled="disabled">
  </AcornColorPicker>
</template>
