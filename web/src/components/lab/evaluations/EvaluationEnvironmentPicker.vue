<script setup lang="ts">
import { nextTick, ref } from "vue";
import { AcornButton, AcornInlineAlert } from "@esconsulting-io/acorn-ui-vue";
import LoadingStatus from "../../LoadingStatus.vue";
import EvaluationSelect from "./EvaluationSelect.vue";

const props = defineProps<{
  label: string;
  choices: { value: string; label: string }[];
  disabled?: boolean;
  loading: boolean;
  failed: boolean;
  helpText?: string;
  retry: () => Promise<void>;
}>();
const value = defineModel<string>({ required: true });
const picker = ref<InstanceType<typeof EvaluationSelect> | null>(null);

async function retry(event: MouseEvent) {
  if (props.loading) return;
  const trigger = event.currentTarget;
  await props.retry();
  const restore = document.activeElement === trigger;
  await nextTick();
  if (restore && !props.failed && [trigger, document.body].includes(document.activeElement)) picker.value?.focus();
}
</script>

<template>
  <AcornInlineAlert v-if="failed" tone="warning" announcement="polite">
    <div data-acorn-inline-alert-message><p>Couldn’t load evaluation environments.</p></div>
    <div data-acorn-inline-alert-actions>
      <AcornButton variant="secondary" size="sm" :loading="loading">
        <button type="button" :aria-disabled="loading ? 'true' : undefined" @click="retry">Retry environments</button>
      </AcornButton>
    </div>
  </AcornInlineAlert>
  <LoadingStatus v-else-if="loading" message="Loading evaluation environments…" />
  <EvaluationSelect v-else ref="picker" v-model="value" :label="label" :choices="choices" :disabled="disabled" :help-text="helpText" />
</template>
