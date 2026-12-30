<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef, watch } from "vue";
import { AcornButton, AcornForm, AcornInlineAlert, AcornStack } from "@es-agentflow/acorn-ui-vue";
import { TaggingModelConflict, TopicsAccessError, type TaggingModel, type TopicsRepository } from "../../lib/conversation-topics";
import { readFailure, retryRead } from "../../lib/read-recovery";
import { AcornText } from "../AcornTypography";
import LoadingStatus from "../LoadingStatus.vue";
import { withSavedModel } from "../../lib/model-display";
import ModelPickerField from "../ModelPickerField.vue";

const props = withDefaults(defineProps<{ repository?: TopicsRepository; active?: boolean; layout?: "vertical" | "horizontal" }>(), { active: true, layout: "vertical" });
const model = shallowRef<TaggingModel | null>(null);
const noModel = "none";
const modelOptions = computed(() => withSavedModel(model.value?.saved, [
  { value: noModel, label: "No model configured" },
  ...(model.value?.options ?? []).map(({ id, name, provider }) => ({ value: id, model: id, label: name, provider })),
]));
const choice = ref(noModel), error = ref(""), notice = ref("");
const selectedModel = computed(() => choice.value === noModel ? null : choice.value);
const denied = ref(false), busy = ref(false), uncertain = ref(false);
const dirty = computed(() => model.value !== null && selectedModel.value !== model.value.saved);
let lifetime = new AbortController();
watch(() => props.repository, () => {
  lifetime.abort();
  lifetime = new AbortController();
  model.value = null;
  choice.value = noModel;
  error.value = notice.value = "";
  denied.value = busy.value = uncertain.value = false;
  if (props.active) void load();
}, { immediate: true });
watch(() => props.active, active => {
  if (active && !model.value && !denied.value && !error.value) void load();
});
onBeforeUnmount(() => lifetime.abort());

function deny() {
  denied.value = true;
  model.value = null;
  choice.value = noModel;
}

async function load(check = false) {
  if (!props.repository || busy.value) return;
  busy.value = true;
  error.value = "";
  const { signal } = lifetime;
  try {
    const repository = props.repository;
    const result = check ? await repository.readModel(signal) : await retryRead(active => repository.readModel(active), signal);
    if (signal.aborted) return;
    model.value = result;
    if (!check || result.saved === selectedModel.value) {
      choice.value = result.saved ?? noModel;
      if (check) notice.value = "Tagging model saved.";
    } else {
      error.value = "The saved tagging model differs from your selection. Review your choice before saving again.";
      if (selectedModel.value !== null && !result.options.some(option => option.id === selectedModel.value)) choice.value = result.saved ?? noModel;
    }
    uncertain.value = false;
  } catch (cause) {
    if (signal.aborted) return;
    if (cause instanceof TopicsAccessError) deny();
    else error.value = check ? "Couldn’t confirm the saved tagging model." : "Couldn’t load the tagging model.";
  } finally {
    if (!signal.aborted) busy.value = false;
  }
}

async function save() {
  if (!props.repository || !model.value || !dirty.value || busy.value || uncertain.value) return;
  const { signal } = lifetime;
  busy.value = true;
  error.value = notice.value = "";
  try {
    await props.repository.saveModel(selectedModel.value, model.value.saved, signal);
    if (!signal.aborted) {
      busy.value = false;
      uncertain.value = true;
      await load(true);
    }
  } catch (cause) {
    if (signal.aborted) return;
    if (cause instanceof TopicsAccessError) deny();
    else if (cause instanceof TaggingModelConflict) {
      busy.value = false;
      await load();
      if (!signal.aborted && !denied.value && model.value) error.value = "The tagging model changed. The current selection has been reloaded.";
    } else {
      const { status } = readFailure(cause);
      uncertain.value = status === undefined || status >= 500 || status === 408;
      error.value = uncertain.value ? "Couldn’t confirm the saved tagging model." : "Couldn’t save the tagging model.";
    }
  } finally {
    if (!signal.aborted) busy.value = false;
  }
}
</script>

<template>
  <AcornStack>
    <AcornText v-if="!repository || denied" role="alert"><p>Only tenant administrators can configure the tagging model.</p></AcornText>
    <LoadingStatus v-else-if="!model && busy" message="Loading the tagging model…" />
    <AcornInlineAlert v-if="error" tone="critical" announcement="assertive">
      <div data-acorn-inline-alert-message><p>{{ error }}</p></div>
      <div v-if="!model || uncertain" data-acorn-inline-alert-actions>
        <AcornButton variant="secondary" size="sm"><button type="button" :disabled="busy" @click="load(uncertain)">{{ uncertain ? "Check saved tagging model" : "Retry" }}</button></AcornButton>
      </div>
    </AcornInlineAlert>
    <AcornForm v-if="model" :layout="layout" control-size="md">
      <form data-acorn-settings-widths aria-label="Tagging model" @submit.prevent="save">
        <AcornStack>
          <ModelPickerField v-model="choice" control-id="tagging-model" label="Tagging model"
            help-text="Tagging across the tenant requires an available model that supports structured output."
            :choices="modelOptions" :disabled="busy || uncertain" />
          <AcornText v-if="notice && !dirty" role="status" size="sm"><p>{{ notice }}</p></AcornText>
          <div>
            <AcornButton variant="primary" :loading="busy"><button type="submit" :disabled="busy || uncertain || !dirty">Save tagging model</button></AcornButton>
          </div>
        </AcornStack>
      </form>
    </AcornForm>
  </AcornStack>
</template>
