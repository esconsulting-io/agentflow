<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from "vue";
import { AcornButton, AcornCombobox, AcornFormField, AcornInlineAlert, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import type { AcornComboboxRef, ComboboxChangeDetail } from "@esconsulting-io/acorn-ui-vue";
import type { EvaluationsRepository, QuestionSet } from "../../../lib/evaluations/contracts";

const props = defineProps<{ repository: EvaluationsRepository; disabled: boolean }>();
const emit = defineEmits<{ loaded: [sets: QuestionSet[]] }>();
const selected = defineModel<string[]>({ required: true });
const picker = ref<AcornComboboxRef | null>(null);
const status = ref<"loading" | "ready" | "error">("loading");
const choices = shallowRef<{ value: string; label: string }[]>([]);
const labels = computed(() => new Map(choices.value.map(option => [option.value, option.label])));
const value = computed(() => selected.value.map(id => ({ value: id, label: labels.value.get(id) ?? id })));
const options = computed(() => {
  const missing = value.value.filter(option => !labels.value.has(option.value));
  return missing.length ? [...choices.value, ...missing] : choices.value;
});
const lifetime = new AbortController();
const { signal } = lifetime;

async function load() {
  status.value = "loading";
  try {
    const sets = new Map<string, QuestionSet>();
    let offset = 0;
    while (!signal.aborted) {
      const { rows, hasMore } = await props.repository.sets(offset, signal);
      if (signal.aborted) return;
      for (const set of rows) sets.set(set.id, set);
      if (!hasMore || !rows.length) break;
      offset += rows.length;
    }
    if (signal.aborted) return;
    const all = [...sets.values()];
    choices.value = all.map(set => ({ value: set.id, label: set.name.trim() || set.id }));
    emit("loaded", all);
    status.value = "ready";
  } catch {
    if (!signal.aborted) status.value = "error";
  }
}

function choose(event: CustomEvent<ComboboxChangeDetail>) {
  if (!event.detail.changed.includes("value")) return;
  const next = event.detail.state.value;
  const element = picker.value?.element;
  if (!element || props.disabled || !Array.isArray(next)) {
    event.preventDefault();
    return;
  }
  if (event.defaultPrevented) return;
  element.value = next;
  selected.value = next.map(option => option.value);
}

onMounted(load);
onBeforeUnmount(() => lifetime.abort());
</script>

<template>
  <AcornStack>
    <AcornFormField label="Question sets" :help-text="status === 'ready' && !selected.length ? 'Select at least one question set.' : undefined">
      <AcornCombobox ref="picker" :multiple="true" selection-layout="truncate" search="local" :selection-only="disabled"
        :options="options" :value="value" :status="status"
        :status-message="status === 'loading' ? 'Loading question sets…' : undefined" @combobox-change-request="choose">
        <input type="text" autocomplete="off" data-acorn-combobox-input aria-label="Question sets"
          :placeholder="selected.length ? undefined : 'Search question sets'" :disabled="disabled">
      </AcornCombobox>
    </AcornFormField>
    <AcornInlineAlert v-if="status === 'error'" tone="critical" announcement="polite">
      <p data-acorn-inline-alert-message>Couldn’t load question sets.</p>
      <div data-acorn-inline-alert-actions>
        <AcornButton variant="secondary" size="sm"><button type="button" :disabled="disabled" @click="load">Retry question sets</button></AcornButton>
      </div>
    </AcornInlineAlert>
  </AcornStack>
</template>
