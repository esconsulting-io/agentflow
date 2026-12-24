<script setup lang="ts">
import ExperimentRunScope from "./ExperimentRunScope.vue";
import LoadingStatus from "../LoadingStatus.vue";
import { formatModelName } from "../../lib/model-display";
import { computed, onBeforeUnmount, ref, shallowRef, watch } from "vue";
import { AcornModelChip, AcornBox, AcornButton, AcornCodeViewer, AcornDialog, AcornInformationList, AcornStack } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../AcornTypography";
import AppIcon from "../AppIcon.vue";
import type { ExperimentsRepository } from "../../lib/experiments";
import type { ExperimentResponseTarget, ExperimentTrace, ExperimentTraceDebug } from "../../lib/experiment-responses";

const props = defineProps<{
  open: boolean; returnFocus: HTMLElement | null; repository: ExperimentsRepository;
  sessionId: string; target: ExperimentResponseTarget;
}>();
const emit = defineEmits<{ close: [] }>();
const heading = ref<HTMLElement | null>(null);
const trace = shallowRef<ExperimentTrace | null>(null), debug = shallowRef<ExperimentTraceDebug[] | null>(null);
const selected = ref(""), loading = ref(false), debugLoading = ref(false);
const error = ref(""), debugError = ref("");
const step = computed(() => trace.value?.steps.find(item => item.id === selected.value));
const extra = computed(() => debug.value?.find(item => item.callId === selected.value));
let operation: AbortController | undefined;

function format(value: unknown) {
  if (value == null) return "";
  return typeof value === "string" ? value : JSON.stringify(value, null, 2);
}
function extent(offset: number | null, duration: number) {
  return `${Math.min(100, Math.max(0, (offset ?? 0) / Math.max(1, duration) * 100))}%`;
}
async function load() {
  operation?.abort();
  if (!props.open || !props.repository.getResponseTrace) return;
  const controller = operation = new AbortController();
  trace.value = null;
  debug.value = null;
  selected.value = "";
  error.value = "";
  debugError.value = "";
  loading.value = true;
  debugLoading.value = false;
  try {
    const result = await props.repository.getResponseTrace(props.sessionId, props.target, controller.signal);
    if (!controller.signal.aborted) { trace.value = result; selected.value = result.steps[0]?.id ?? ""; }
  } catch {
    if (!controller.signal.aborted) error.value = "Couldn’t load the saved trace.";
  } finally {
    if (!controller.signal.aborted) loading.value = false;
  }
}
async function loadDebug() {
  if (!operation || operation.signal.aborted || !props.repository.getResponseDebug || debugLoading.value) return;
  const signal = operation.signal;
  debugLoading.value = true;
  debugError.value = "";
  try {
    const result = await props.repository.getResponseDebug(props.sessionId, props.target, signal);
    if (!signal.aborted) debug.value = result;
  } catch (error) {
    if (signal.aborted) return;
    const status = (error as { status_code?: number } | null)?.status_code;
    debugError.value = status === 403 ? "Debug details require additional access." :
      status === 404 ? "Debug details are unavailable for this response." : "Couldn’t load debug details. Try again.";
  } finally {
    if (!signal.aborted) debugLoading.value = false;
  }
}
watch(() => props.open, () => { void load(); });
onBeforeUnmount(() => operation?.abort());
</script>

<template>
  <Teleport to="body">
    <AcornDialog :open="open" controlled :initial-focus-element="heading" :final-focus-element="returnFocus"
      @dialog-open-change="!$event.detail.open && emit('close')">
      <section data-acorn-dialog-content class="experiment-trace-dialog">
        <header>
          <AcornHeading size="sm"><h2 ref="heading" data-acorn-dialog-title tabindex="-1">Execution trace</h2></AcornHeading>
          <AcornButton data-acorn-modal-header-close variant="ghost" size="icon-sm">
            <button type="button" data-acorn-dialog-close aria-label="Close dialog">
              <AppIcon name="action.close" data-acorn-button-icon="start" />
            </button>
          </AcornButton>
        </header>
        <div data-acorn-dialog-body>
          <AcornBox><AcornStack>
            <LoadingStatus v-if="loading" message="Loading saved trace…" />
            <template v-else-if="error">
              <AcornText role="alert"><p>{{ error }}</p></AcornText>
              <AcornButton variant="secondary" size="sm"><button type="button" @click="load">Retry trace</button></AcornButton>
            </template>
            <template v-else-if="trace">
              <ExperimentRunScope :scope="trace.recordedScope" presentation="trace" />
              <AcornText v-if="!trace.steps.length"><p>No trace was recorded for this response.</p></AcornText>
              <div v-else class="experiment-trace-layout">
                <AcornStack>
                  <AcornHeading size="sm"><h3>Execution steps</h3></AcornHeading>
                  <ul class="experiment-trace-steps">
                    <li v-for="row in trace.steps" :key="row.id" :class="{ 'experiment-trace-child': row.parentId }">
                      <AcornButton :variant="row.id === selected ? 'secondary' : 'ghost'" size="sm">
                        <button type="button" :aria-pressed="row.id === selected" @click="selected = row.id">{{ row.label }}</button>
                      </AcornButton>
                      <meter v-if="row.durationMs !== null && row.durationMs > 0 && trace.durationMs > 0" aria-hidden="true"
                        class="experiment-trace-duration" min="0" max="1" value="1"
                        :style="{ '--trace-offset': extent(row.offsetMs, trace.durationMs), '--trace-duration': extent(row.durationMs, trace.durationMs) }"></meter>
                      <AcornText size="sm" tone="secondary"><span>{{ row.durationMs === null ? 'Duration unavailable' : `${row.durationMs} ms` }}</span></AcornText>
                    </li>
                  </ul>
                </AcornStack>
                <AcornStack v-if="step" aria-live="polite">
                  <AcornHeading size="sm"><h3>{{ step.label }}</h3></AcornHeading>
                  <AcornInformationList><dl>
                    <div><dt>Operation</dt><dd>{{ step.operation }}</dd></div>
                    <div v-if="step.offsetMs !== null"><dt>Start offset</dt><dd>{{ step.offsetMs }} ms</dd></div>
                    <div v-if="step.durationMs !== null"><dt>Duration</dt><dd>{{ step.durationMs }} ms</dd></div>
                    <div v-if="step.status"><dt>Status</dt><dd>{{ step.status === 'end' ? 'Completed' : step.status }}</dd></div>
                    <div v-if="extra?.model"><dt>Model</dt><dd><AcornModelChip :model="extra.model" :label="formatModelName(extra.model)" overflow="wrap" /></dd></div>
                    <div v-if="extra?.inputTokens != null"><dt>Input tokens</dt><dd>{{ extra.inputTokens }}</dd></div>
                    <div v-if="extra?.outputTokens != null"><dt>Output tokens</dt><dd>{{ extra.outputTokens }}</dd></div>
                    <div v-if="extra?.durationMs != null"><dt>Model duration</dt><dd>{{ extra.durationMs }} ms</dd></div>
                    <div v-if="extra?.phaseCount"><dt>Recorded phases</dt><dd>{{ extra.phaseCount }}</dd></div>
                  </dl></AcornInformationList>
                  <template v-for="item in [{ label: 'Input', value: step.input }, { label: 'Output', value: step.output }, { label: 'Error', value: step.error }]" :key="item.label">
                    <template v-if="format(item.value)">
                      <AcornHeading size="sm"><h4>{{ item.label }}</h4></AcornHeading>
                      <AcornCodeViewer :content="format(item.value)" :language="typeof item.value === 'string' ? 'plaintext' : 'json'" :label="item.label" wrap :line-numbers="false" :show-copy="false" />
                    </template>
                  </template>
                </AcornStack>
              </div>
              <AcornButton v-if="repository.getResponseDebug && !debug" variant="secondary" size="sm" :loading="debugLoading">
                <button type="button" :disabled="debugLoading" @click="loadDebug">Load debug details</button>
              </AcornButton>
              <AcornText v-if="debugError" role="status" size="sm"><p>{{ debugError }}</p></AcornText>
              <AcornText v-else-if="debug && !debug.length" role="status" size="sm"><p>No debug details were recorded for this response.</p></AcornText>
            </template>
          </AcornStack></AcornBox>
        </div>
      </section>
    </AcornDialog>
  </Teleport>
</template>
