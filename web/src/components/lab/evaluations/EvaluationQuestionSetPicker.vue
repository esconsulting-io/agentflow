<script setup lang="ts">
import { setPurpose, setTitle } from "./evaluation-format";
import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from "vue";
import { AcornButton, AcornCombobox, AcornFormField, AcornInlineAlert, AcornStack } from "@es-agentflow/acorn-ui-vue";
import type { AcornComboboxRef, ComboboxChangeDetail } from "@es-agentflow/acorn-ui-vue";
import type { CatalogPage, EvaluationsRepository, QuestionSet } from "../../../lib/evaluations/contracts";

const props = defineProps<{ repository: EvaluationsRepository; disabled: boolean; reviews?: boolean }>();
const emit = defineEmits<{ loaded: [sets: QuestionSet[]] }>();
const selected = defineModel<string[]>({ required: true });
const picker = ref<AcornComboboxRef | null>(null);
const status = ref<"loading" | "ready" | "error">("loading");
const setsById = shallowRef(new Map<string, QuestionSet>());
const choices = computed(() => {
  const first = setsById.value.get(selected.value[0] ?? "");
  const catalog = [...setsById.value.values()];
  const mixed = new Set(catalog.map(setPurpose)).size > 1;
  return catalog.filter(set =>
    (!first || setPurpose(set) === setPurpose(first)) &&
    (props.reviews === undefined || !!set.questions[0]?.turns[0]?.reviewed_turn_count === props.reviews)
  ).map(set => ({ value: set.id, label: mixed ? `${setTitle(set)} — ${setPurpose(set)}` : setTitle(set) }));
});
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
    let cursor: string | null = null;
    do {
      const page: CatalogPage<QuestionSet> = await props.repository.sets(cursor, signal);
      if (signal.aborted) return;
      for (const set of page.rows) sets.set(set.id, set);
      cursor = page.next;
    } while (cursor !== null);
    const all = [...sets.values()];
    setsById.value = sets;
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
