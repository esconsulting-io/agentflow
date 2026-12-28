<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue';
import {
  AcornBadge, AcornBox, AcornButton, AcornCodeViewer, AcornConfigurationForm, AcornContentSection,
  AcornForm, AcornFormField, AcornInlineAlert, AcornLoadingIndicator, AcornPanel, AcornStack, AcornTabs, AcornText, AcornTextArea,
} from '@es-agentflow/acorn-ui-vue';
import type { ConfigurationChangeDetail, ConfigurationFormConfiguration, ConfigurationValues, TabsChangeRequestDetail } from '@es-agentflow/acorn-ui-vue';
import { AcornHeading } from '../AcornTypography';
import type { CatalogRow, ToolsCatalogRepository } from '../../lib/tools-catalog';
import type { ToolsHost } from '../../lib/tools-workspace';
import { toolRunAgent } from '../../lib/tool-execution';
import { beginToolRun, finishToolRun, pendingToolRun } from '../../lib/tools-operation-outcomes';
import { ToolsOperationError } from '../../lib/tool-settings';
import type { ToolSettings } from '../../lib/tool-settings';
import { formatToolTestJson, parseToolTestJson, toolTestArguments, toolTestFields } from '../../lib/tool-test-fields';
import { withRequiredLabels } from '../../lib/required-label';

const props = defineProps<{ open: boolean; tool: CatalogRow; host: ToolsHost; repository: ToolsCatalogRepository; contextKey: string }>();
const emit = defineEmits<{ close: [] }>();
const currentTool = shallowRef<ToolSettings | null>(null);
const inputsLoading = ref(false), inputsReady = ref(false);
const fields = computed(() => toolTestFields(currentTool.value?.inputSchema ?? props.tool.toolInfo?.inputSchema ?? {}));
const initialValues = computed(() => Object.fromEntries(fields.value.map(field => [field.control.key, field.initial])));
const values = ref<ConfigurationValues>({});
const configuration = computed<ConfigurationFormConfiguration>(() => withRequiredLabels({
  fields: fields.value.map(field => field.control), values: values.value, defaults: initialValues.value,
}));
const inputTab = ref<'fields' | 'json'>('fields');
const json = ref('{}'), jsonEdited = ref(false);
const jsonValidation = computed(() => parseToolTestJson(fields.value, json.value));
const unsyncedJson = computed(() => jsonEdited.value && !jsonValidation.value.fieldValues);
const validation = computed(() => toolTestArguments(fields.value, values.value));
const fieldErrors = computed(() => Object.fromEntries(Object.entries(validation.value.errors)
  .filter(([key]) => values.value[key] !== initialValues.value[key])));
const testHeading = ref<HTMLHeadingElement | null>(null), runButton = ref<HTMLButtonElement | null>(null), retryButton = ref<HTMLButtonElement | null>(null);
const busy = ref(false), error = ref(''), inputLoadError = ref(''), completed = ref(false), result = shallowRef<unknown>();
const target = computed(() => toolRunAgent(props.tool.toolInfo, props.host));
const agentName = computed(() => props.host.agents?.find(agent => agent.id === target.value)?.name
  ?? props.tool.toolInfo?.agentName ?? 'Assigned agent');
const outcomeUnknown = computed(() => Boolean(target.value && props.tool.toolInfo
  && pendingToolRun({ key: props.contextKey, host: props.host }, target.value, props.tool.toolInfo.name)));
const locked = computed(() => busy.value);
const canRun = computed(() => props.open && props.host.state === 'ready' && props.host.permissions.execute
  && Boolean(target.value) && inputsReady.value && !inputsLoading.value && !locked.value && !outcomeUnknown.value
  && (inputTab.value === 'json' ? Boolean(jsonValidation.value.args) : Object.keys(validation.value.errors).length === 0));
const missingRequired = computed(() => inputTab.value === 'fields' && !locked.value && fields.value.some(({ control, required }) =>
  required && validation.value.args[control.key] === undefined && !fieldErrors.value[control.key]));
const resultJson = computed(() => result.value === null || result.value === undefined ? null : JSON.stringify(result.value, null, 2));
let request: AbortController | null = null;

function resetValues() {
  values.value = { ...initialValues.value };
  json.value = formatToolTestJson(fields.value, values.value);
  jsonEdited.value = false;
  inputTab.value = 'fields';
}
async function reset() {
  request?.abort(); request = null;
  busy.value = false; error.value = ''; inputLoadError.value = ''; completed.value = false; result.value = undefined;
  currentTool.value = null; inputsLoading.value = false; inputsReady.value = false;
  resetValues();
  if (!props.open || !target.value || !props.tool.toolInfo) return;
  if ((props.tool.toolInfo.source === 'system' || props.host.operationsUrl?.startsWith('/demo/')) && props.tool.toolInfo.inputSchema) {
    inputsReady.value = true;
    resetValues();
    return;
  }
  const active = request = new AbortController(), context = { key: props.contextKey, host: props.host };
  inputsLoading.value = true;
  try {
    const saved = await props.repository.retrieveTool(context, target.value, props.tool.id, active.signal);
    if (request !== active || active.signal.aborted || !props.open) return;
    if (saved.id !== props.tool.id || saved.name !== props.tool.toolInfo.name) throw new Error('Tool identity changed.');
    currentTool.value = saved; inputsReady.value = true; resetValues();
  } catch {
    if (request === active && !active.signal.aborted && props.open) inputLoadError.value = 'Couldn’t load tool inputs. Close and reopen the test to try again.';
  } finally { if (request === active) inputsLoading.value = false; }
}
watch([() => props.open, () => props.tool.id, () => props.contextKey, () => target.value,
  () => JSON.stringify([props.host.identity, props.host.state, props.host.permissions.execute])], reset, { immediate: true });
onBeforeUnmount(() => { request?.abort(); request = null; });

function change(detail: ConfigurationChangeDetail) {
  if (locked.value || inputTab.value !== 'fields') return;
  values.value = detail.values;
  if (completed.value || error.value) { completed.value = false; result.value = undefined; error.value = ''; }
  if (!unsyncedJson.value) { json.value = formatToolTestJson(fields.value, values.value); jsonEdited.value = false; }
}
function changeJson(event: Event) {
  if (locked.value || !(event.target instanceof HTMLTextAreaElement)) return;
  json.value = event.target.value; jsonEdited.value = true;
  if (completed.value || error.value) { completed.value = false; result.value = undefined; error.value = ''; }
}
function changeInputTab(event: CustomEvent<TabsChangeRequestDetail>) {
  const tab = event.detail.value;
  if (tab !== 'fields' && tab !== 'json') return;
  if (tab === 'fields' && jsonEdited.value && jsonValidation.value.fieldValues) {
    values.value = jsonValidation.value.fieldValues as ConfigurationValues;
    json.value = formatToolTestJson(fields.value, values.value);
    jsonEdited.value = false;
  }
  inputTab.value = tab;
}
async function run() {
  if (!canRun.value || !props.tool.toolInfo) return;
  const args = inputTab.value === 'json' ? jsonValidation.value.args : validation.value.args;
  if (!args) return;
  const current = request = new AbortController(), agentId = target.value, name = props.tool.toolInfo.name;
  const context = { key: props.contextKey, host: props.host };
  const focusTarget = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  busy.value = true; error.value = ''; completed.value = false; result.value = undefined;
  try {
    beginToolRun(context, agentId, name);
    const output = await props.repository.runTool(context, agentId, name, args, current.signal);
    finishToolRun(context, agentId, name);
    if (current !== request || current.signal.aborted || !props.open) return;
    result.value = output; completed.value = true;
  } catch (reason) {
    if (reason instanceof ToolsOperationError && reason.status > 0 && reason.status !== 202) finishToolRun(context, agentId, name);
    if (current === request && !current.signal.aborted && props.open) error.value = reason instanceof Error ? reason.message : 'Tool execution failed.';
  } finally {
    if (current === request && !current.signal.aborted) {
      busy.value = false; await nextTick();
      if (current === request && props.open && error.value && retryButton.value) {
        retryButton.value.focus({ preventScroll: true });
      } else if (current === request && props.open && document.activeElement === document.body) {
        const destination = focusTarget?.isConnected && !focusTarget.matches(':disabled') ? focusTarget : canRun.value ? retryButton.value ?? runButton.value : testHeading.value;
        destination?.focus({ preventScroll: true });
      }
    }
  }
}
defineExpose({ busy, focusHeading: () => testHeading.value?.focus({ preventScroll: true }) });
</script>

<template>
  <AcornPanel :label="`Test ${props.tool.name}`" dismiss-action="close" dismiss-label="Close tool test" dismiss-icon-only @panel-dismiss-request="!busy && emit('close')">
    <AcornHeading slot="header" size="sm"><h3 ref="testHeading" tabindex="-1">Test {{ props.tool.name }}</h3></AcornHeading>
    <AcornBox inset="md">
      <AcornStack>
        <AcornContentSection>
          <AcornHeading slot="heading" size="sm"><h4>Agent Used for Test</h4></AcornHeading>
          <AcornBadge v-if="target" data-agent-identity>{{ agentName }}</AcornBadge>
          <AcornInlineAlert v-else tone="warning"><div data-acorn-inline-alert-message><p>No agent is available to run this tool.</p></div></AcornInlineAlert>
        </AcornContentSection>
        <AcornContentSection>
          <AcornHeading slot="heading" size="sm"><h4>Parameters</h4></AcornHeading>
          <AcornForm layout="vertical" control-size="sm">
            <form id="tool-test-form" aria-label="Tool test parameters" novalidate @submit.prevent="run">
              <AcornTabs :value="inputTab" controlled label="Tool input format" @tabs-change-request="changeInputTab">
                <div data-acorn-tabs-list="underline">
                  <button type="button" data-acorn-tabs-tab="fields">Fields</button>
                  <button type="button" data-acorn-tabs-tab="json">JSON</button>
                </div>
                <div data-acorn-tabs-panels class="tool-input-panels">
                  <section data-acorn-tabs-panel="fields">
                    <AcornStack>
                      <AcornInlineAlert v-if="unsyncedJson" tone="info"><div data-acorn-inline-alert-message><p>The JSON tab has edits that are not reflected in these fields.</p></div></AcornInlineAlert>
                      <AcornInlineAlert v-if="inputLoadError" tone="critical" announcement="assertive"><div data-acorn-inline-alert-message role="alert"><p>{{ inputLoadError }}</p></div></AcornInlineAlert>
                      <template v-else-if="inputsLoading"><AcornLoadingIndicator aria-hidden="true" /><AcornText size="sm" role="status"><p>Loading tool inputs…</p></AcornText></template>
                      <fieldset v-else-if="inputsReady && fields.length" class="tool-test-fields" :disabled="locked" aria-label="Tool test arguments">
                        <AcornConfigurationForm :configuration="configuration" mode="edit" layout="wide" :field-errors="fieldErrors" @configuration-change="change" />
                      </fieldset>
                      <AcornText v-else-if="inputsReady" size="sm" tone="secondary"><p>This tool has no input parameters.</p></AcornText>
                      <AcornText v-if="missingRequired" size="sm" tone="secondary"><p>Complete the required parameters to run the tool.</p></AcornText>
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
        <AcornContentSection>
          <AcornHeading slot="heading" size="sm"><h4>Result</h4></AcornHeading>
          <AcornInlineAlert v-if="outcomeUnknown" tone="warning" announcement="assertive"><div data-acorn-inline-alert-message><p>The tool execution outcome remains unknown. No execution receipt is available to verify it. This run can’t be retried.</p></div></AcornInlineAlert>
          <AcornInlineAlert v-else-if="error" tone="critical" announcement="assertive">
            <div data-acorn-inline-alert-message><p>The tool failed to run: {{ error }} Your inputs are still available.</p></div>
            <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button ref="retryButton" type="submit" form="tool-test-form" :disabled="!canRun">Run test again</button></AcornButton></div>
          </AcornInlineAlert>
          <template v-else-if="busy"><AcornText size="sm" role="status"><p>Running tool…</p></AcornText></template>
          <template v-else-if="completed">
            <AcornText v-if="resultJson === null" size="sm" role="status"><p>Completed. No result returned.</p></AcornText>
            <AcornCodeViewer v-else :content="resultJson" language="json" label="Tool result" wrap :show-copy="false" :line-numbers="false" />
          </template>
          <AcornText v-else-if="!inputLoadError" size="sm" tone="secondary"><p>Run the tool to see its output.</p></AcornText>
        </AcornContentSection>
      </AcornStack>
    </AcornBox>
    <AcornButton v-if="!inputLoadError && !error" slot="footer" variant="primary" size="sm" :loading="busy">
      <button ref="runButton" type="submit" form="tool-test-form" :disabled="!canRun">Run tool</button>
    </AcornButton>
  </AcornPanel>
</template>

<style scoped>
.tool-input-panels { padding-block-start: var(--acorn-space-sm); }
.tool-test-fields { min-inline-size: 0; margin: 0; padding: 0; border: 0; }
</style>
