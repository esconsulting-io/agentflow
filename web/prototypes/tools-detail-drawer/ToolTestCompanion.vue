<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, useId } from 'vue';
import {
  AcornApprovalCard, AcornBadge, AcornBox, AcornButton, AcornCodeViewer, AcornConfigurationForm,
  AcornContentSection, AcornEmptyState, AcornForm, AcornFormField, AcornHeading, AcornInlineAlert,
  AcornPanel, AcornStack, AcornTabs, AcornText, AcornTextArea,
} from '@esconsulting-io/acorn-ui-vue';
import type { ApprovalCardReview, ConfigurationChangeDetail, ConfigurationFormConfiguration, TabsChangeRequestDetail } from '@esconsulting-io/acorn-ui-vue';
import LoadingStatus from '../../src/components/LoadingStatus.vue';
import { formatToolTestJson, parseToolTestJson, toolTestArguments, toolTestFields } from './tool-test-fields';
import type { ToolTestTarget } from './tool-test-examples';

const props = defineProps<{
  toolName: string;
  target: ToolTestTarget;
}>();
defineEmits<{ close: [] }>();
const heading = ref<HTMLHeadingElement | null>(null);
const results = ref<HTMLElement | null>(null);
const resultsHeading = ref<HTMLHeadingElement | null>(null);
const resultsHeadingId = useId();
const formId = useId();
const runHintId = useId();
const fields = toolTestFields(props.target.schema);
const initialValues = Object.fromEntries(fields.map(field => [field.control.key, field.initial]));
const configuration = shallowRef<ConfigurationFormConfiguration>({
  fields: fields.map(field => field.control), values: initialValues, defaults: initialValues,
});
const values = shallowRef(configuration.value.values);
const inputTab = ref<'fields' | 'json'>('fields');
const json = ref(formatToolTestJson(fields, values.value));
const jsonEdited = ref(false);
const jsonValidation = computed(() => parseToolTestJson(fields, json.value));
const unsyncedJson = computed(() => jsonEdited.value && !jsonValidation.value.fieldValues);
const validation = computed(() => toolTestArguments(fields, values.value));
const fieldErrors = computed(() => Object.fromEntries(Object.entries(validation.value.errors)
  .filter(([key]) => values.value[key] !== initialValues[key])));

type TestRun =
  | { state: 'idle' | 'running' | 'denied' }
  | { state: 'approval'; review: ApprovalCardReview; args: Record<string, unknown> }
  | { state: 'result'; value: unknown }
  | { state: 'error'; message: string };
const run = shallowRef<TestRun>({ state: 'idle' });
const locked = computed(() => run.value.state === 'running' || run.value.state === 'approval');
const canRun = computed(() => !locked.value && (inputTab.value === 'json'
  ? Boolean(jsonValidation.value.args)
  : !Object.keys(validation.value.errors).length));
const missingRequired = computed(() => inputTab.value === 'fields' && !locked.value && fields.some(({ control, required }) =>
  required && validation.value.args[control.key] === undefined
  && !fieldErrors.value[control.key],
));
const resultText = computed(() => {
  if (run.value.state !== 'result') return '';
  const value = run.value.value;
  return value !== null && typeof value === 'object' ? JSON.stringify(value, null, 2) : String(value ?? 'null');
});
let timer: number | undefined;
let runNumber = 0;

function change(detail: ConfigurationChangeDetail) {
  if (locked.value || inputTab.value !== 'fields') return;
  if (fields.every(({ control }) => detail.values[control.key] === values.value[control.key])) return;
  values.value = detail.values;
  if (run.value.state !== 'idle') run.value = { state: 'idle' };
  if (!unsyncedJson.value) {
    json.value = formatToolTestJson(fields, values.value);
    jsonEdited.value = false;
  }
}

function changeJson(event: Event) {
  if (locked.value || !(event.target instanceof HTMLTextAreaElement)) return;
  if (event.target.value === json.value) return;
  json.value = event.target.value;
  jsonEdited.value = true;
  if (run.value.state !== 'idle') run.value = { state: 'idle' };
}

function changeInputTab(event: CustomEvent<TabsChangeRequestDetail>) {
  const tab = event.detail.value;
  if (tab !== 'fields' && tab !== 'json') return;
  if (tab === 'fields' && jsonEdited.value && jsonValidation.value.fieldValues) {
    values.value = jsonValidation.value.fieldValues;
    configuration.value = { ...configuration.value, values: values.value };
  }
  inputTab.value = tab;
}

function revealResults(focus = false) {
  void nextTick(() => {
    results.value?.scrollIntoView({ block: 'nearest' });
    if (focus) resultsHeading.value?.focus({ preventScroll: true });
  });
}

function execute(args: Record<string, unknown>, approved = false) {
  run.value = { state: 'running' };
  revealResults(approved);
  timer = window.setTimeout(() => {
    timer = undefined;
    try {
      run.value = { state: 'result', value: props.target.execute(args, approved) };
    } catch (error) {
      run.value = { state: 'error', message: error instanceof Error ? error.message : 'The sample tool couldn’t finish. Run the test again.' };
    }
    revealResults();
  }, 450);
}

function start() {
  const args = inputTab.value === 'json' ? jsonValidation.value.args : validation.value.args;
  if (!canRun.value || !args) return;
  if (!props.target.requiresApproval) {
    execute(args);
    return;
  }
  run.value = {
    state: 'approval', args,
    review: { id: `${formId}-${++runNumber}`, summary: [], parameters: JSON.stringify(args, null, 2) },
  };
  revealResults();
}

function approve() {
  if (run.value.state === 'approval') execute(run.value.args, true);
}

function deny() {
  if (run.value.state !== 'approval') return;
  run.value = { state: 'denied' };
  revealResults(true);
}

onBeforeUnmount(() => window.clearTimeout(timer));
defineExpose({ focusHeading: () => heading.value?.focus({ preventScroll: true }) });
</script>

<template>
  <AcornPanel label="Test tool" dismiss-action="close" dismiss-label="Close tool test" dismiss-icon-only
    @panel-dismiss-request="$emit('close')">
    <AcornHeading slot="header" size="sm"><h3 ref="heading" tabindex="-1">Test tool</h3></AcornHeading>
    <AcornBox inset="md">
      <AcornStack gap="--acorn-space-lg">
        <AcornContentSection>
          <AcornHeading slot="heading" size="sm"><h4>Agent Used for Test</h4></AcornHeading>
          <AcornText slot="description" size="sm" tone="secondary">
                <p>The test uses this agent’s assignment and the tool’s approval settings.</p>
          </AcornText>
          <AcornBadge>{{ target.agent.name }}</AcornBadge>
        </AcornContentSection>

        <AcornContentSection>
          <AcornHeading slot="heading" size="sm"><h4>Parameters</h4></AcornHeading>
          <AcornForm layout="vertical" control-size="sm">
            <form :id="formId" aria-label="Tool test parameters" novalidate @submit.prevent="start">
              <AcornTabs :value="inputTab" controlled label="Tool input format" @tabs-change-request="changeInputTab">
                <div data-acorn-tabs-list="underline">
                  <button type="button" data-acorn-tabs-tab="fields">Fields</button>
                  <button type="button" data-acorn-tabs-tab="json">JSON</button>
                </div>
                <div data-acorn-tabs-panels class="tool-input-panels">
                  <section data-acorn-tabs-panel="fields">
                    <AcornStack gap="--acorn-space-sm">
                      <AcornInlineAlert v-if="unsyncedJson" tone="info" announcement="polite">
                        <div data-acorn-inline-alert-message>The JSON tab still has your edits. Review these fields before running.</div>
                      </AcornInlineAlert>
                      <fieldset v-if="fields.length" class="tool-test-fields" :disabled="locked" aria-label="Tool test arguments">
                        <AcornConfigurationForm :configuration="configuration" mode="edit" layout="wide"
                          :field-errors="fieldErrors" @configuration-change="change" />
                      </fieldset>
                      <AcornText v-else size="sm" tone="secondary"><p>This tool has no input parameters.</p></AcornText>
                      <AcornText v-if="missingRequired" size="sm" tone="secondary">
                        <p :id="runHintId">Complete the required parameters to run the tool.</p>
                      </AcornText>
                    </AcornStack>
                  </section>
                  <section data-acorn-tabs-panel="json">
                    <AcornTextArea>
                      <AcornFormField label="JSON arguments" :error-message="jsonValidation.error ?? ''">
                        <textarea rows="8" spellcheck="false" autocomplete="off" :value="json" :disabled="locked" @input="changeJson" />
                      </AcornFormField>
                    </AcornTextArea>
                  </section>
                </div>
              </AcornTabs>
            </form>
          </AcornForm>
        </AcornContentSection>

        <section ref="results" :aria-labelledby="resultsHeadingId">
          <AcornContentSection>
            <AcornHeading slot="heading" size="sm"><h4 :id="resultsHeadingId" ref="resultsHeading" tabindex="-1">Results</h4></AcornHeading>
            <AcornInlineAlert v-if="run.state === 'error'" tone="critical" announcement="assertive">
              <div data-acorn-inline-alert-message><p>{{ run.message }}</p></div>
            </AcornInlineAlert>
            <AcornApprovalCard v-else-if="run.state === 'approval'" :action-title="toolName"
              description="Approve the sample run with these parameters." :review="run.review"
              :on-approve="approve" :on-deny="deny" auto-focus />
            <LoadingStatus v-else-if="run.state === 'running'" message="Running tool…" />
            <AcornText v-else-if="run.state === 'denied'" size="sm" role="status"><p>Run denied.</p></AcornText>
            <template v-else-if="run.state === 'result'">
              <AcornCodeViewer v-if="run.value !== null && typeof run.value === 'object'" :content="resultText"
                language="json" label="Tool result" wrap :line-numbers="false" />
              <AcornText v-else size="sm" role="status"><p>{{ resultText }}</p></AcornText>
            </template>
            <AcornEmptyState v-else :value="{ heading: 'No results yet', headingLevel: 5, description: 'Run the tool to see its output.' }" />
          </AcornContentSection>
        </section>
      </AcornStack>
    </AcornBox>

    <AcornButton slot="footer" variant="primary" size="sm" :loading="run.state === 'running'">
      <button type="submit" :form="formId"
        :aria-disabled="!canRun || undefined" :aria-describedby="missingRequired ? runHintId : undefined">
        Run tool
      </button>
    </AcornButton>
  </AcornPanel>
</template>

<style scoped>
.tool-input-panels { padding-block-start: var(--acorn-space-sm); }

.tool-test-fields {
  min-inline-size: 0;
  margin: 0;
  padding: 0;
  border: 0;
}
</style>
