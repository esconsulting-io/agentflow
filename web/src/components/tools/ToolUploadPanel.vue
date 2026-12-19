<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef,watch } from 'vue';
import { AcornBadge, AcornBox, AcornButton, AcornConfirmationDialog, AcornDisclosure, AcornFileUpload, AcornForm, AcornFormField, AcornInformationList, AcornLoadingIndicator, AcornStack, AcornTextArea } from '@esconsulting-io/acorn-ui-vue';
import type { FileUploadItem, FileUploadSelectDetail } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import CreateDrawer from '../CreateDrawer.vue';
import type { ToolsOperationContext, ToolsRepository } from '../../lib/tools-repository';
import { TOOL_MODULE_MAX_BYTES, moduleFingerprint, namedToolModule, prepareToolModule } from '../../lib/tool-module-import';
import type { ListedToolkit } from "../../lib/responses/toolkits.ts";
import type { ToolModuleDraft, ToolModuleImportResult, ToolModulePreview } from '../../lib/tool-module-import';
import { ToolsOperationError } from '../../lib/tool-settings';
import { TOOL_UPLOAD_EXAMPLES } from '../../lib/tool-module-examples';
import ToolModuleExport from './ToolModuleExport.vue';
import {beginModuleWrite,finishModuleWrite,pendingModuleWrite} from '../../lib/tools-operation-outcomes';
import {toolsResourceKey} from '../../lib/tools-workspace';
const props = defineProps<{ context: ToolsOperationContext; repository: ToolsRepository; initial: ToolModuleDraft | null; returnFocus: HTMLElement | null }>();
const emit = defineEmits<{ close: []; uploaded: [result: ToolModuleImportResult,origin:ToolsOperationContext] }>();
const drawer = ref<InstanceType<typeof CreateDrawer> | null>(null), filename = ref(props.initial?.filename ?? ''), source = ref(props.initial?.source ?? '');
const file = shallowRef<File | null>(null), reading = ref(false), validating = ref(false), importing = ref(false), uncertain = ref(false);
const fileError = ref(''), validationError = ref(''), importError = ref(''), fingerprint = ref('');
const preview = shallowRef<ToolModulePreview | null>(null), names = ref<Record<string, string>>({}), expanded = ref<string | null>(null);
const replacement = shallowRef<ListedToolkit | null>(null), replacementOpen = ref(false), checkingReplacement = ref(false), uploadButton = ref<HTMLButtonElement | null>(null);
const removedTools = computed(() => replacement.value?.tools.filter(tool => !preview.value?.tools.some(next => (names.value[next.export_name] ?? next.name) === tool.name)) ?? []);
const moduleVersion = (value: ListedToolkit | null) => JSON.stringify(value ? [value.module_name, value.sha256, value.tools] : null);
let request: AbortController | null = null, readGeneration = 0, alive = true;
const owner=()=>JSON.stringify([props.context.key,toolsResourceKey(props.context),props.context.host.mainAgentId,props.context.host.permissions.manage]);
watch(owner,()=>{readGeneration++;request?.abort();request=null;filename.value='';source.value='';file.value=null;reading.value=false;validating.value=false;importing.value=false;checkingReplacement.value=false;uncertain.value=false;fileError.value='';clearValidation();});
const busy = computed(() => reading.value || validating.value || importing.value || checkingReplacement.value);
const draft = computed(() => { try { return { value: filename.value ? prepareToolModule(filename.value, source.value) : null, error: '' }; } catch (error) { return { value: null, error: error instanceof Error ? error.message : 'Invalid module.' }; } });
const named = computed(() => { try { return { value: draft.value.value ? namedToolModule(draft.value.value, names.value) : null, error: '' }; } catch (error) { return { value: null, error: error instanceof Error ? error.message : 'Invalid tool name.' }; } });
const current = computed(() => Boolean(preview.value && draft.value.value && fingerprint.value === moduleFingerprint(draft.value.value)));
const previousOutcome=computed(()=>draft.value.value?pendingModuleWrite(props.context,draft.value.value.module_name):undefined);
const canValidate = computed(() => Boolean(named.value.value && !busy.value && !uncertain.value&&!previousOutcome.value && !fileError.value && props.context.host.permissions.manage&&props.context.host.configurationScope!=='override'));
const canUpload = computed(() => Boolean(current.value && canValidate.value && props.context.host.mainAgentId));
const files = computed<FileUploadItem[]>(() => file.value ? [{ id: 'module', file: file.value, status: 'selected', actions: [] }] : []);
const title = (value: string) => value.replace(/[_-]+/g, ' ').replace(/\b\w/g, char => char.toUpperCase());
function exportToggle(exportName: string, open: boolean) { if (open) expanded.value = exportName;else if (expanded.value === exportName) expanded.value = null; }
function clearValidation() { replacementOpen.value = false;replacement.value = null;preview.value = null;fingerprint.value = '';expanded.value = null;names.value = {};validationError.value = '';importError.value = ''; }
function changeSource(value: string) { if (busy.value) return;source.value = value;fileError.value = '';clearValidation(); }
async function choose(event: CustomEvent<FileUploadSelectDetail>) {
  const selected = event.detail.files[0];if (!selected || busy.value) return;
  fileError.value = '';validationError.value = '';importError.value = '';
  if (selected.size > TOOL_MODULE_MAX_BYTES) { fileError.value = 'Tool modules must be 500 KB or smaller.';return; }
  try { prepareToolModule(selected.name, '// Reading module'); } catch (error) { fileError.value = error instanceof Error ? error.message : 'Choose a supported module.';return; }
  const generation = ++readGeneration,who=owner();reading.value = true;
  try {
    const text = await selected.text();const accepted = prepareToolModule(selected.name, text);
    if (!alive || generation !== readGeneration||who!==owner()) return;
    filename.value = accepted.filename;source.value = accepted.source;file.value = selected;clearValidation();
  } catch (error) { if (alive && generation === readGeneration) fileError.value = error instanceof Error ? error.message : 'Could not read the module.'; }
  finally { if (alive && generation === readGeneration) reading.value = false; }
}
function differentFile() { if (busy.value) return;readGeneration++;filename.value = '';source.value = '';file.value = null;fileError.value = '';uncertain.value = false;clearValidation(); }
async function validate() {
  if (!canValidate.value || !named.value.value) return;
  const input = structuredClone(named.value.value),who=owner(), currentRequest = request = new AbortController();validating.value = true;validationError.value = '';importError.value = '';fingerprint.value = '';
  try {
    const [output, modules] = await Promise.all([props.repository.validateToolkit(props.context, input, currentRequest.signal), props.repository.listToolkits(props.context, currentRequest.signal)]);
    if (!alive || request !== currentRequest || currentRequest.signal.aborted||who!==owner()) return;
    replacement.value = modules.find(module => module.module_name === input.module_name) ?? null;
    preview.value = output;source.value = input.source;names.value = {};expanded.value = null;fingerprint.value = moduleFingerprint(input);
  } catch (error) { if (alive && request === currentRequest && !currentRequest.signal.aborted) { preview.value = null;validationError.value = error instanceof Error ? error.message : 'Module validation failed.'; } }
  finally { if (alive && request === currentRequest && !currentRequest.signal.aborted) validating.value = false; }
}
async function upload(confirmed = false) {
  if (!canUpload.value || !named.value.value || !draft.value.value) return;
  if (confirmed) replacementOpen.value = false;
  const input = structuredClone(named.value.value), original = draft.value.value.source, agentId = props.context.host.mainAgentId!,captured=props.context;
  const currentRequest = request = new AbortController();checkingReplacement.value = true;importError.value = '';validationError.value = '';
  try {
    const modules = await props.repository.listToolkits(captured,currentRequest.signal);
    if (!alive || request !== currentRequest || currentRequest.signal.aborted || owner() !== JSON.stringify([captured.key,toolsResourceKey(captured),captured.host.mainAgentId,captured.host.permissions.manage])) return;
    const latest = modules.find(module => module.module_name === input.module_name) ?? null;
    if (moduleVersion(latest) !== moduleVersion(replacement.value)) { clearValidation();throw new Error('The saved module changed. Validate again to review the replacement before uploading.'); }
    if (latest && !confirmed) { replacementOpen.value = true;return; }
    replacementOpen.value = false;checkingReplacement.value = false;importing.value = true;
    if (input.source !== original) await props.repository.validateToolkit(props.context, input, currentRequest.signal);
    if (!alive || request !== currentRequest || currentRequest.signal.aborted) return;
    if(props.context.key!==captured.key||toolsResourceKey(props.context)!==toolsResourceKey(captured)||!props.context.host.permissions.manage||props.context.host.configurationScope==='override'||props.context.host.mainAgentId!==agentId)return;
    beginModuleWrite(captured,input.module_name,preview.value!.sha256,agentId);
    const output = await props.repository.importToolkit(captured, input, agentId, currentRequest.signal);finishModuleWrite(captured,input.module_name);
    if (!alive || request !== currentRequest || currentRequest.signal.aborted) return;
    if(props.context.key!==captured.key||toolsResourceKey(props.context)!==toolsResourceKey(captured))return;emit('uploaded', output,captured);
  } catch (error) {if(error instanceof ToolsOperationError&&error.status!==202)finishModuleWrite(captured,input.module_name); if (alive && request === currentRequest && !currentRequest.signal.aborted) { uncertain.value = error instanceof ToolsOperationError && error.status === 202;importError.value = error instanceof Error ? error.message : 'Module import failed.'; } }
  finally { if (alive && request === currentRequest && !currentRequest.signal.aborted) { importing.value = false;checkingReplacement.value = false; } }
}
function close() { if (busy.value) return;emit('close'); }
async function refreshOutcome(){const input=draft.value.value,pending=previousOutcome.value;if(!input||!pending||busy.value)return;const captured=props.context,currentRequest=request=new AbortController();validating.value=true;try{const modules=await props.repository.listToolkits(captured,currentRequest.signal);if(!alive||request!==currentRequest||currentRequest.signal.aborted||toolsResourceKey(props.context)!==toolsResourceKey(captured))return;if(!modules.some(item=>item.module_name===input.module_name&&item.sha256===pending.sha256))throw new Error('The module import remains unconfirmed. An absent or different saved module does not permit another import.');importError.value='The saved module version matches, but the target agent assignment cannot be verified by this module listing. Import outcome remains unconfirmed; another upload is unavailable.';}catch(error){if(alive&&!currentRequest.signal.aborted)importError.value=error instanceof Error?error.message:'The module import remains unconfirmed.';}finally{if(alive&&request===currentRequest&&!currentRequest.signal.aborted)validating.value=false;}}
onBeforeUnmount(() => { alive = false;readGeneration++;request?.abort();request = null; });
defineExpose({ focusHeading: () => drawer.value?.focusHeading(), requestClose: close, busy,dirty:computed(()=>filename.value!==(props.initial?.filename??'')||source.value!==(props.initial?.source??'')) });
</script>
<template>
  <CreateDrawer ref="drawer" id="tool-upload-panel" open :title="initial || replacement ? 'Replace module' : 'Upload tool'"
    heading-id="tool-upload-heading" form-id="tool-upload-form" submit-label="Upload" :submit-visible="false"
    close-aria-label="Close tool module" :close-disabled="busy" :initial-focus="null" :return-focus="returnFocus" @close="close">
    <AcornStack>
      <template v-if="previousOutcome"><AcornText size="sm" role="alert"><p>A previous module import is unconfirmed. Read saved modules before another upload.</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" :disabled="busy" @click="refreshOutcome">Check module outcome</button></AcornButton></template>
      <AcornText v-if="initial || replacement" size="sm"><p>Replacing this module updates included tools and removes tools left out of the new file.</p></AcornText>
      <AcornText v-if="removedTools.length" size="sm"><p>{{ removedTools.length }} {{ removedTools.length === 1 ? 'tool will' : 'tools will' }} be removed: {{ removedTools.map(tool => tool.name).join(', ') }}.</p></AcornText>
      <AcornDisclosure label="Requirements and examples"><AcornStack>
        <AcornHeading size="sm"><h4>Module requirements</h4></AcornHeading>
        <AcornInformationList><dl><div><dt>Tools</dt><dd>Every exported function becomes a tool. Use @name to set its API name.</dd></div><div><dt>Module name</dt><dd>Derived from the filename. Uploading the same name replaces that module and retires absent exports.</dd></div><div><dt>JSDoc tags</dt><dd>@description, @name, @param, @group, @tags, @icon, @requireApproval, @allowNet, @integrationDependencies</dd></div><div><dt>Network</dt><dd>Declare allowed outbound hosts with @allowNet. Return JSON-serializable data.</dd></div><div><dt>Limits</dt><dd>One module per upload, up to 500 KB. Supported files: .js, .mjs, .ts, .mts.</dd></div></dl></AcornInformationList>
        <AcornButton variant="link" size="sm"><a href="https://docs.useagentflow.co/concepts/tools" target="_blank" rel="noopener noreferrer">Tool docs</a></AcornButton>
        <AcornHeading size="sm"><h4>Start from an example</h4></AcornHeading>
        <div v-for="example in TOOL_UPLOAD_EXAMPLES" :key="example.id"><AcornText size="sm"><p>{{ example.title }} — {{ example.summary }}</p></AcornText><AcornButton variant="secondary" size="sm"><a :href="'data:text/typescript;charset=utf-8,' + encodeURIComponent(example.source)" :download="example.filename" :aria-label="'Download ' + example.filename">Download {{ example.filename }}</a></AcornButton></div>
      </AcornStack></AcornDisclosure>
      <AcornText v-if="fileError || draft.error" size="sm" role="alert"><p>{{ fileError || draft.error }}</p></AcornText>
      <AcornText v-if="validationError" size="sm" role="alert"><p>Validation failed: {{ validationError }}</p></AcornText>
      <AcornText v-if="importError" size="sm" role="alert"><p>{{ uncertain ? 'Import not verified: ' : 'Import failed: ' }}{{ importError }}</p></AcornText>
      <AcornText v-if="named.error" size="sm" role="alert"><p>{{ named.error }}</p></AcornText>
      <AcornForm layout="vertical"><form id="tool-upload-form" @submit.prevent><fieldset class="agent-form-fields" :disabled="busy || uncertain">
        <legend class="sr-only">Tool module</legend>
        <AcornFileUpload :items="files" variant="area" presentation="compact" label="Choose a module file" description="Drop a .js, .mjs, .ts or .mts file here. Up to 500 KB." @file-upload-select-request="choose">
          <input id="tool-module-file" type="file" data-acorn-file-upload-input aria-label="Tool module file" accept=".js,.mjs,.ts,.mts" :disabled="busy || uncertain">
        </AcornFileUpload>
        <AcornText v-if="reading" size="sm" role="status"><p>Reading module…</p></AcornText>
        <template v-if="filename"><AcornStack>
          <AcornInformationList><dl><div><dt>Module name</dt><dd>{{ draft.value?.module_name }}</dd></div><div><dt>Filename</dt><dd>{{ filename }}</dd></div></dl></AcornInformationList>
          <AcornBadge size="sm" :tone="current ? 'success' : validationError ? 'danger' : 'neutral'">{{ current ? 'Validated' : validationError ? 'Validation failed' : 'Not validated' }}</AcornBadge>
          <AcornTextArea><AcornFormField label="Module source"><textarea :value="source" rows="14" spellcheck="false" @input="changeSource(($event.target as HTMLTextAreaElement).value)"></textarea></AcornFormField></AcornTextArea>
          <AcornButton variant="secondary" size="sm"><button type="button" @click="differentFile">Upload a different file</button></AcornButton>
        </AcornStack></template>
        <section v-if="preview && current"><AcornStack>
          <AcornText size="sm" role="status"><p>Ready to upload {{ preview.tools.length }} {{ preview.tools.length === 1 ? 'tool' : 'tools' }}</p></AcornText>
          <AcornText v-if="!preview.tools.length" size="sm"><p>No exported tools were returned.</p></AcornText>
          <AcornDisclosure v-for="tool in preview.tools" :key="tool.export_name" :label="title(names[tool.export_name] || tool.name)" :open="expanded === tool.export_name" @disclosure-toggle="exportToggle(tool.export_name, $event.detail.open)"><ToolModuleExport v-if="expanded === tool.export_name" :tool="tool" :name-value="names[tool.export_name] ?? tool.name" :busy="busy" @name="names = { ...names, [tool.export_name]: $event }" /></AcornDisclosure>
        </AcornStack></section>
      </fieldset></form></AcornForm>
      <AcornText v-if="current && !context.host.mainAgentId" size="sm"><p>A target agent is required to upload this module.</p></AcornText>
      <template v-if="validating || importing || checkingReplacement"><AcornLoadingIndicator aria-hidden="true"/><AcornText size="sm" role="status"><p>{{ validating ? 'Validating module…' : checkingReplacement ? 'Checking saved module…' : 'Importing module…' }}</p></AcornText></template>
    </AcornStack>
    <template #footer-actions>
      <AcornButton variant="secondary" size="sm" :loading="validating"><button type="button" :disabled="!canValidate" @click="validate">Validate</button></AcornButton>
      <AcornButton variant="primary" size="sm" :loading="importing || checkingReplacement"><button ref="uploadButton" type="button" :disabled="!canUpload" @click="upload()">{{ replacement ? 'Review replacement' : 'Upload' }}</button></AcornButton>
    </template>
    <Teleport to="body"><AcornConfirmationDialog :open="replacementOpen" :final-focus-element="uploadButton" @confirmation-action="$event.detail.action === 'confirm' ? upload(true) : replacementOpen = false"><section data-acorn-confirmation-dialog-content class="tool-delete-dialog"><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Replace {{ replacement?.module_name }}?</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornStack><AcornText size="sm"><p data-acorn-confirmation-dialog-message>Replace the saved module with this source? Included tools will be updated.</p></AcornText><AcornText v-if="removedTools.length" size="sm"><p>These tools will be removed and will no longer be available to agents:</p></AcornText><ul v-if="removedTools.length"><li v-for="tool in removedTools" :key="tool.id">{{ tool.name }}</li></ul><AcornText v-else size="sm"><p>No existing tools will be removed.</p></AcornText></AcornStack></AcornBox></div><footer class="tool-settings-actions"><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Keep editing</button></AcornButton>
<AcornButton :variant="removedTools.length ? 'destructive' : 'primary'" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>{{ removedTools.length ? 'Remove tools and replace module' : 'Replace module' }}</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport>
  </CreateDrawer>
</template>
