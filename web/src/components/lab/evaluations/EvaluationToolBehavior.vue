<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from "vue";
import { AcornButton, AcornFormField, AcornInlineAlert, AcornStack, AcornTextArea } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import ItemDetailInformation from "../../item-detail/ItemDetailInformation.vue";
import SettingsSection from "../../settings/SettingsSection.vue";
import LoadingStatus from "../../LoadingStatus.vue";
import EvaluationSelect from "./EvaluationSelect.vue";
import type { CaseInput, QuestionSetRepository, MockTool, ToolMock, Turn } from "../../../lib/evaluations/contracts";

const props = defineProps<{ repository: QuestionSetRepository; question: CaseInput; number: number; editable: boolean; busy: boolean; agentId?: string;
  turnIndex?: number; splitMocks?: boolean; mockTarget?: HTMLElement | null }>();
const emit = defineEmits<{ update: [question: CaseInput]; invalid: [value: boolean]; mock: [toolName: string | null, opener?: HTMLElement] }>();
const tools = ref<MockTool[] | null>(null), tool = ref(""), loading = ref(false), error = ref("");
const draft = ref<{ mock: ToolMock; text: string } | null>(null);
const mockInput = ref<HTMLTextAreaElement | null>(null);
type ToolField = "required_tool_calls" | "forbidden_tool_calls";
const rawToolNames = ref<Partial<Record<ToolField, string>>>({});
const namesEvent = computed(() => props.splitMocks ? "input" : "change");
const lifetime = new AbortController();
const names = computed(() => [{ value:"",label:"Choose a tool" }, ...(tools.value ?? []).filter(item =>
  !props.question.tool_mocks?.some(mock => mock.tool_id === item.tool_id)).map(item => ({value:item.tool_id,label:item.label}))]);
onBeforeUnmount(() => { lifetime.abort(); emit("invalid", false); });

function toolNames(turn: Turn, key: ToolField) {
  return rawToolNames.value[key] ?? turn[key]?.join("\n") ?? "";
}
function setNames(index: number, key: ToolField, value: string) {
  if (props.splitMocks) rawToolNames.value[key] = value;
  const names = value.split(/[\n,]/).map(name => name.trim()).filter(Boolean);
  emit("update", { ...props.question, turns: props.question.turns.map((turn, i) => i === index ? { ...turn, [key]: names } : turn) });
}
function setMocks(value: ToolMock[]) { emit("update", { ...props.question, tool_mocks: value }); }
async function loadTools() {
  if (lifetime.signal.aborted || loading.value) return;
  loading.value = true; error.value = "";
  try { const result = await props.repository.mockTools(props.agentId, lifetime.signal); if (!lifetime.signal.aborted) tools.value = result; }
  catch { if (!lifetime.signal.aborted) error.value = "Tool mock templates are unavailable in this workspace."; }
  finally { if (!lifetime.signal.aborted) loading.value = false; }
}
function edit(mock: ToolMock, opener?: HTMLElement) {
  draft.value = { mock, text: JSON.stringify(mock.response, null, 2) };
  error.value = "";
  if (props.editable) emit("invalid", true);
  if (props.splitMocks) emit("mock", mock.tool_name, opener);
}
async function add(event: MouseEvent) {
  if (!tool.value || loading.value || draft.value || !props.editable || props.busy) return;
  const opener = event.currentTarget as HTMLElement;
  loading.value = true; error.value = "";
  emit("invalid", true);
  try {
    const { tool_id, tool_name, contract_hash, response } = await props.repository.mockTemplate(tool.value, lifetime.signal);
    if (!lifetime.signal.aborted) edit({ tool_id, tool_name, contract_hash, response }, opener);
  } catch { if (!lifetime.signal.aborted) error.value = "Couldn’t load the saved response template for this tool."; }
  finally {
    if (!lifetime.signal.aborted) {
      loading.value = false;
      if (!draft.value) emit("invalid", false);
    }
  }
}
function closeDraft() {
  draft.value = null; error.value = "";
  if (!props.splitMocks) tool.value = "";
  emit("invalid", false);
  if (props.splitMocks) emit("mock", null);
}
function resetToolNames() { rawToolNames.value = {}; }
function hasDraftChanges() {
  return Boolean(props.editable && draft.value && draft.value.text !== JSON.stringify(draft.value.mock.response, null, 2));
}
defineExpose({ closeDraft, hasDraftChanges, mockInput, resetToolNames });
function apply() {
  const value = draft.value;
  if (!value) return;
  try {
    const response: unknown = JSON.parse(value.text);
    const updated = { ...value.mock, response }, mocks = props.question.tool_mocks ?? [];
    const index = mocks.findIndex(item => item.tool_id === updated.tool_id);
    setMocks(index === -1 ? [...mocks, updated] : mocks.map((item, i) => i === index ? updated : item));
    closeDraft();
  } catch { error.value = "Enter a valid JSON response for this tool."; }
}
</script>
<template>
  <SettingsSection :title="splitMocks ? 'Tool expectations' : `Tool expectations for question ${number}`" variant="form" :heading-level="3">
    <template v-for="(turn, index) in question.turns" :key="index">
      <template v-if="editable && (turnIndex === undefined || turnIndex === index)">
        <AcornTextArea><AcornFormField :label="`Expected tools for turn ${index + 1}`" help-text="Enter exact tool names, one per line.">
          <textarea :value="toolNames(turn, 'required_tool_calls')" rows="2" placeholder="e.g. load_wiki" :disabled="busy"
            @[namesEvent]="(event: Event) => setNames(index, 'required_tool_calls', (event.target as HTMLTextAreaElement).value)"></textarea>
        </AcornFormField></AcornTextArea>
        <AcornTextArea><AcornFormField :label="`Forbidden tools for turn ${index + 1}`" help-text="Enter exact tool names, one per line.">
          <textarea :value="toolNames(turn, 'forbidden_tool_calls')" rows="2" placeholder="e.g. send_email" :disabled="busy"
            @[namesEvent]="(event: Event) => setNames(index, 'forbidden_tool_calls', (event.target as HTMLTextAreaElement).value)"></textarea>
        </AcornFormField></AcornTextArea>
      </template>
      <ItemDetailInformation v-else-if="turnIndex === undefined || turnIndex === index" :rows="[
        { key: 'required', label: `Expected tools for turn ${index + 1}`, value: turn.required_tool_calls?.join(', ') || 'None' },
        { key: 'forbidden', label: `Forbidden tools for turn ${index + 1}`, value: turn.forbidden_tool_calls?.join(', ') || 'None' },
      ]" stacked flush />
    </template>
    <AcornHeading size="sm"><h4>Mocked responses</h4></AcornHeading>
    <AcornText v-if="!editable && !question.tool_mocks?.length" size="sm"><p>None</p></AcornText>
    <AcornStack v-for="mock in question.tool_mocks" :key="mock.tool_id">
      <AcornText size="sm"><p>{{ mock.tool_name }}</p></AcornText>
      <AcornButton v-if="!editable && splitMocks" variant="secondary" size="sm">
        <button type="button" @click="edit(mock, $event.currentTarget as HTMLElement)">View {{ mock.tool_name }} mock</button>
      </AcornButton>
      <AcornText v-else-if="!editable" size="sm"><p class="mock-response">{{ JSON.stringify(mock.response, null, 2) }}</p></AcornText>
      <div v-else class="tool-actions">
        <AcornButton variant="secondary" size="sm"><button type="button" :disabled="busy || !!draft" @click="edit(mock, $event.currentTarget as HTMLElement)">Edit {{ mock.tool_name }}</button></AcornButton>
        <AcornButton variant="secondary" size="sm"><button type="button" :disabled="busy || !!draft" @click="setMocks((question.tool_mocks ?? []).filter(item => item.tool_id !== mock.tool_id))">Remove {{ mock.tool_name }} mock</button></AcornButton>
      </div>
    </AcornStack>
    <template v-if="editable && (!draft || splitMocks)">
      <AcornButton v-if="!tools" variant="secondary" size="sm"><button type="button" :disabled="loading || busy" @click="loadTools">{{ error ? 'Retry tool templates' : 'Add mocked response' }}</button></AcornButton>
      <template v-else>
        <EvaluationSelect v-model="tool" label="Mocked tool" :choices="names" :disabled="loading || busy || !!draft" />
        <AcornButton variant="secondary" size="sm"><button type="button" :disabled="!tool || loading || busy || !!draft" @click="add">Load response template</button></AcornButton>
      </template>
    </template>
    <Teleport v-if="draft" :to="mockTarget ?? 'body'" :disabled="!mockTarget">
      <AcornStack v-if="!splitMocks || mockTarget">
        <AcornTextArea v-if="editable"><AcornFormField label="Mock response (JSON)" :error-message="splitMocks ? error || undefined : undefined">
          <textarea ref="mockInput" v-model="draft.text" rows="6" placeholder='e.g. {"status":"ok"}' :disabled="busy"></textarea>
        </AcornFormField></AcornTextArea>
        <AcornText v-else size="sm"><p class="mock-response">{{ draft.text }}</p></AcornText>
        <div v-if="editable" class="tool-actions">
          <AcornButton variant="secondary" size="sm"><button type="button" :disabled="busy" @click="apply">Use mock response</button></AcornButton>
          <AcornButton v-if="!splitMocks" variant="ghost" size="sm"><button type="button" @click="closeDraft">Cancel mock edit</button></AcornButton>
        </div>
      </AcornStack>
    </Teleport>
    <LoadingStatus v-if="loading" message="Loading tool templates…" />
    <template v-if="error && !(splitMocks && draft)">
      <AcornInlineAlert v-if="splitMocks" tone="critical" announcement="polite">
        <div data-acorn-inline-alert-message><p>{{ error }}</p></div>
      </AcornInlineAlert>
      <AcornText v-else size="sm" role="alert"><p>{{ error }}</p></AcornText>
    </template>
  </SettingsSection>
</template>
<style scoped>
.tool-actions { display: flex; flex-wrap: wrap; gap: var(--acorn-space-sm); }
.mock-response { white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
