<script setup lang="ts">
import DrawerDeleteMenu from '../DrawerDeleteMenu.vue';
import ToolDetailsDrawer from "./ToolDetailsDrawer.vue";
import DrawerRegion from '../DrawerRegion.vue';
import SettingsSection from "../settings/SettingsSection.vue";
import UnsavedChangesFooter from '../settings/UnsavedChangesFooter.vue';
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue';
import { AcornBox, AcornButton, AcornConfigurationForm, AcornConfirmationDialog, AcornForm, AcornFormField, AcornInformationList, AcornInput, AcornLoadingIndicator, AcornStack } from '@es-agentflow/acorn-ui-vue';
import type { ConfigurationChangeDetail, ConfigurationFormConfiguration } from '@es-agentflow/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import type { CatalogRow, ToolsCatalogRepository } from '../../lib/tools-catalog';
import type { ToolsHost } from '../../lib/tools-workspace';
import { toolDraft, toolMetadataPatch, ToolsOperationError } from '../../lib/tool-settings';
import type { ToolDraft, ToolSettings } from '../../lib/tool-settings';
import ToolTestingPanel from './ToolTestingPanel.vue';
import { toolRunAgent } from '../../lib/tool-execution';
import { retryRead } from '../../lib/read-recovery';
import type { ToolkitExport } from "../../lib/responses/toolkits.ts";
import type {ToolModuleDraft} from '../../lib/tool-module-import';
import {deleteJournal,editableModuleExport,findToolModule,reconcileDeletion,reconcileRename,renameJournal,runDeletion,runRename} from '../../lib/tool-module-maintenance';
import type {DeleteJournal,RenameJournal} from '../../lib/tool-module-maintenance';
import ToolModuleSection from './ToolModuleSection.vue';
import {beginToolWrite,finishToolWrite,pendingToolWrite,verifyToolWrite} from '../../lib/tools-operation-outcomes';
import {toolsActiveElement} from '../../lib/tools-focus';

const props = defineProps<{ tool: CatalogRow; repository: ToolsCatalogRepository; host: ToolsHost | null; contextKey: string; returnFocus: HTMLElement; refresh: () => Promise<void>; maintained:(replacementId:string|null)=>Promise<void> }>();
const emit = defineEmits<{ close: []; 'open-module':[source:HTMLButtonElement,draft:ToolModuleDraft] }>();
const drawer = ref<InstanceType<typeof ToolDetailsDrawer> | null>(null);
const heading = computed(() => drawer.value?.heading ?? null);
const editButton = ref<HTMLButtonElement | null>(null);
const settingsForm = ref<HTMLFormElement | null>(null);
const testingPanel=ref<InstanceType<typeof ToolTestingPanel>|null>(null);
const testing = ref(false), testButton = ref<HTMLButtonElement | null>(null);
const loadedInputSchema = shallowRef<Record<string, unknown> | undefined>();
const inputSchemaLoading = ref(false), inputSchemaError = ref('');
const previousOutcome=ref(false);
const mode = ref<'view' | 'loading' | 'edit'>('view'), busy = ref(false), saving = ref(false), error = ref(''), readOnly = ref(false), conflict = ref(false), refreshError = ref(false);
const baseline = shallowRef<ToolSettings | null>(null), draft = ref<ToolDraft | null>(null), configuration = shallowRef<ConfigurationFormConfiguration | null>(null);
const workspaceConfiguration = computed<ConfigurationFormConfiguration | null>(() => configuration.value ? {
  fields: configuration.value.fields.filter(field => ['enabled', 'requiresApproval'].includes(field.key)),
  values: Object.fromEntries(configuration.value.fields.filter(field => ['enabled', 'requiresApproval'].includes(field.key)).map(field => [field.key, configuration.value!.values[field.key]])),
  defaults: Object.fromEntries(configuration.value.fields.filter(field => ['enabled', 'requiresApproval'].includes(field.key)).map(field => [field.key, configuration.value!.defaults[field.key]])),
} : null);
const definitionConfiguration = computed<ConfigurationFormConfiguration | null>(() => configuration.value ? {
  fields: configuration.value.fields.filter(field => ['description', 'group', 'tags'].includes(field.key)),
  values: Object.fromEntries(configuration.value.fields.filter(field => ['description', 'group', 'tags'].includes(field.key)).map(field => [field.key, configuration.value!.values[field.key]])),
  defaults: Object.fromEntries(configuration.value.fields.filter(field => ['description', 'group', 'tags'].includes(field.key)).map(field => [field.key, configuration.value!.defaults[field.key]])),
} : null);
const module=shallowRef<ToolkitExport|null>(null),moduleLoading=ref(false),moduleError=ref(''),apiName=ref('');
const rename=shallowRef<RenameJournal|null>(null),renamePartial=ref(false),renameReconciled=ref(false);
const deletion=shallowRef<DeleteJournal|null>(null),deleteOpen=ref(false),deleteError=ref(''),deletePartial=ref(false),deleteReconciled=ref(false),deleteButton=ref<HTMLButtonElement|null>(null);
const canEdit = computed(() => props.host?.state === 'ready' && props.host.configurationScope!=='override' && Boolean(props.tool.toolInfo) && Boolean(props.host.permissions.manage && ['custom','toolkit'].includes(props.tool.toolInfo?.source??'') || props.host.permissions.approval && props.host.mainAgentId));
const metadataEditable = computed(() => Boolean(scopeWritable.value&&props.host?.permissions.manage && baseline.value && ['custom','toolkit'].includes(baseline.value.source)));
const approvalEditable = computed(() => Boolean(scopeWritable.value&&props.host?.permissions.approval && props.host.mainAgentId));
const canRename=computed(()=>Boolean(metadataEditable.value&&baseline.value?.agentId&&editableModuleExport(module.value,baseline.value.name)));
const nameChanged=computed(()=>Boolean(baseline.value&&apiName.value.trim()!==baseline.value.name));
const dirty = computed(() => Boolean(baseline.value && draft.value && (metadataEditable.value && (toolMetadataPatch(baseline.value, draft.value) || draft.value.enabled !== baseline.value.enabled || nameChanged.value) || approvalEditable.value && draft.value.requiresApproval !== baseline.value.requiresApproval)));
const offersDelete = computed(() => {
  const info = props.tool.toolInfo, host = props.host;
  return Boolean(host?.state === 'ready' && host.configurationScope !== 'override' && host.permissions.manage
    && (info?.source === 'custom' || info?.source === 'toolkit' && info.agentId));
});
const deleteDisabledReason = computed(() => {
  const info = props.tool.toolInfo;
  if (busy.value) return 'Wait for the current operation to finish.';
  if (renamePartial.value) return 'Resolve the rename before deleting this tool.';
  if (previousOutcome.value) return 'Resolve the unconfirmed change before deleting this tool.';
  if (moduleLoading.value) return 'Wait for the module source to load.';
  if (moduleError.value) return 'Retry loading the module source before deleting this tool.';
  if (!module.value) return info?.source === 'custom' ? undefined : 'The uploaded module for this tool could not be found.';
  if (module.value.tools.length !== 1 && !editableModuleExport(module.value, info?.name ?? '')) return 'This tool cannot be removed from its uploaded module.';
  return undefined;
});
const canDelete = computed(() => offersDelete.value && !deleteDisabledReason.value);
const deleteDescription=computed(()=>!module.value?'Delete this tool from the catalog and remove its assignment from every agent that currently uses it.':module.value.tools.length===1?'Uninstall '+module.value.module_name+' and remove its only tool from the catalog.':'Remove this export from '+module.value.module_name+' and deactivate it. Other tools in the module will stay active.');
let request: AbortController | null = null;
let moduleRequest:AbortController|null=null;
let schemaRequest: AbortController | null = null;
let generation = 0;
const operationContext = () => ({ key: props.contextKey, host: props.host! });
const scopeWritable=computed(()=>props.host?.configurationScope!=='override');
const sourceLabel = computed(() => ({ custom: 'Custom', system: 'System', 'custom-api': 'Custom API', toolkit: 'Toolkit', mcp: 'MCP' } as const)[props.tool.toolInfo?.source ?? 'system']);
function reset() {
  generation++;
  schemaRequest?.abort();
  schemaRequest = null;
  loadedInputSchema.value = undefined;
  inputSchemaLoading.value = false;
  inputSchemaError.value = '';
 request?.abort();request = null;moduleRequest?.abort();moduleRequest=null;module.value=null;moduleError.value='';moduleLoading.value=false;apiName.value='';rename.value=null;renamePartial.value=false;renameReconciled.value=false;deletion.value=null;deleteOpen.value=false;deleteError.value='';deletePartial.value=false;deleteReconciled.value=false;testing.value = false;mode.value = 'view';busy.value = false;saving.value = false;error.value = '';baseline.value = null;draft.value = null;configuration.value = null;readOnly.value = false;conflict.value = false;refreshError.value = false;previousOutcome.value=Boolean(props.host&&pendingToolWrite(operationContext(),props.tool.id));if(previousOutcome.value)error.value='A previous tool write is unconfirmed. Read current values before another change.'; }
async function loadModule(){if(!props.host||props.host.state!=='ready'||!props.host.permissions.manage||!props.tool.toolInfo||!['custom','toolkit'].includes(props.tool.toolInfo.source))return;const recoverFocus=document.activeElement instanceof HTMLButtonElement&&document.activeElement.textContent==='Retry module source';moduleRequest?.abort();moduleError.value='';const current=moduleRequest=new AbortController(),context=operationContext(),toolId=props.tool.id;moduleLoading.value=true;try{const result=await findToolModule(props.repository,context,toolId,current.signal);if(moduleRequest!==current||current.signal.aborted)return;module.value=result;if(result&&pendingToolWrite(context,toolId,result.module_name)){previousOutcome.value=true;error.value='A previous module operation is unconfirmed. Read current source and assignments before another change.';}}catch(reason){if(moduleRequest===current&&!current.signal.aborted)moduleError.value=reason instanceof Error?reason.message:'The uploaded module could not be loaded.';}finally{if(moduleRequest===current&&!current.signal.aborted){moduleLoading.value=false;await nextTick();if(recoverFocus&&document.activeElement===document.body)heading.value?.focus({preventScroll:true});}}}
async function loadInputSchema() {
  const host = props.host, info = props.tool.toolInfo;
  if (!host || host.state !== 'ready' || !info || info.inputSchema !== undefined || loadedInputSchema.value) return;
  const agentId = toolRunAgent(info, host);
  if (!agentId) return;
  schemaRequest?.abort();
  const current = schemaRequest = new AbortController();
  const id = props.tool.id, contextKey = props.contextKey, identity = JSON.stringify(host.identity), version = generation;
  inputSchemaLoading.value = true;
  inputSchemaError.value = '';
  try {
    const saved = await retryRead(
      signal => props.repository.retrieveTool({ key: contextKey, host }, agentId, id, signal),
      current.signal,
    );
    if (schemaRequest !== current || current.signal.aborted || generation !== version) return;
    if (props.tool.id !== id || props.contextKey !== contextKey || !props.host
      || JSON.stringify(props.host.identity) !== identity || toolRunAgent(props.tool.toolInfo, props.host) !== agentId
      || saved.id !== id || saved.name !== info.name || saved.source !== info.source) return;
    if (saved.inputSchema !== undefined) loadedInputSchema.value = saved.inputSchema;
  } catch {
    if (schemaRequest === current && !current.signal.aborted) inputSchemaError.value = 'Couldn’t load parameter information.';
  } finally {
    if (schemaRequest === current) {
      schemaRequest = null;
      inputSchemaLoading.value = false;
    }
  }
}
watch([() => props.tool.id, () => props.contextKey, () => props.host?.state,
  () => JSON.stringify(props.host?.identity), () => props.host ? toolRunAgent(props.tool.toolInfo, props.host) : ''],
() => { reset(); void loadModule(); void loadInputSchema(); }, { immediate: true });
watch(()=>props.host,(host,previous)=>{if(host&&previous&&host.mainAgentId!==previous.mainAgentId){request?.abort();generation++;busy.value=false;readOnly.value=true;conflict.value=true;draft.value=null;configuration.value=null;mode.value='view';error.value='MainAgent changed. Read current values before another change.';return;}if(!host?.permissions.manage||!host?.permissions.approval){request?.abort();generation++;busy.value=false;readOnly.value=true;draft.value=null;configuration.value=null;mode.value='view';error.value='Tool settings are read-only in this workspace.';}});
onBeforeUnmount(reset);
function configure() {
  if (!draft.value) return;
  const fields: ConfigurationFormConfiguration['fields'] = [
    ...(metadataEditable.value ? [
      { key: 'description', kind: 'multiline' as const, label: 'Description' },
      { key: 'group', kind: 'text' as const, label: 'Group' },
      { key: 'tags', kind: 'text' as const, label: 'Tags', helpText: 'Separate tags with commas.' },
      { key: 'enabled', kind: 'boolean' as const, label: 'Enabled' },
    ] : []),
    ...(approvalEditable.value ? [{ key: 'requiresApproval', kind: 'boolean' as const, label: 'Require Approval' }] : []),
  ];
  const values = Object.fromEntries(fields.map(field => [field.key, draft.value![field.key as keyof ToolDraft]]));
  configuration.value = { fields, values, defaults: { ...values } };
}
async function edit() {
  if (!canEdit.value || busy.value) return;
  const editFocus = toolsActiveElement();
  request?.abort();const current = request = new AbortController();mode.value = 'loading';error.value = '';conflict.value = false;readOnly.value = false;
  try {
    const result = await props.repository.retrieveTool(operationContext(), props.tool.toolInfo?.agentId ?? props.host!.mainAgentId ?? '', props.tool.id, current.signal);
    if (request !== current || current.signal.aborted) return;
    const verified=verifyToolWrite(operationContext(),result);previousOutcome.value=!verified;readOnly.value=!verified;conflict.value=!verified;if(!verified)error.value='A previous tool write is still unconfirmed. Current values do not prove the original operation completed; another write is unavailable.';baseline.value = result;draft.value = toolDraft(result);apiName.value=result.name;rename.value=null;renamePartial.value=false;renameReconciled.value=false;configure();mode.value = 'edit';
    await nextTick();await new Promise<void>(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve())));
    const active = toolsActiveElement();
    if (current === request && !current.signal.aborted && (!active || active === document.body || active === editFocus)) {
      const first = settingsForm.value?.querySelector<HTMLElement>('textarea:not(:disabled)')
        ?? settingsForm.value?.querySelector<HTMLElement>('input:not(:disabled):not([type="checkbox"])')
        ?? settingsForm.value?.querySelector<HTMLElement>('select:not(:disabled)')
        ?? settingsForm.value?.querySelector<HTMLElement>('input[type="checkbox"]:not(:disabled)');
      first?.focus();
    }
  } catch (reason) { if (request === current && !current.signal.aborted) { mode.value = 'view';error.value = reason instanceof Error ? reason.message : 'Could not load current tool values.'; } }
}
function change(event: ConfigurationChangeDetail) {
  if (!draft.value || busy.value) return;
  const active = toolsActiveElement();
  const name = active?.getAttribute('name');
  draft.value = { ...draft.value, ...event.values } as ToolDraft;
  void nextTick().then(() => {
    if (toolsActiveElement() !== document.body) return;
    const target = active?.isConnected ? active : name
      ? settingsForm.value?.querySelector<HTMLElement>(`[name="${CSS.escape(name)}"]`) : null;
    target?.focus({ preventScroll: true });
  });
}
function clear() { if (busy.value || renamePartial.value || previousOutcome.value || !baseline.value) return;draft.value=toolDraft(baseline.value);apiName.value=baseline.value.name;rename.value=null;renameReconciled.value=false;if(!readOnly.value&&!conflict.value)error.value='';configure(); }
async function refresh() {
  const current = generation;
  try { await props.refresh();if (current === generation) refreshError.value = false; }
  catch { if (current === generation) refreshError.value = true; }
}
async function save() {
  if ((!dirty.value&&!rename.value) || busy.value || readOnly.value || conflict.value || renamePartial.value&&!renameReconciled.value || !baseline.value || !draft.value || !props.host) return;
  request?.abort();const current = request = new AbortController();busy.value = true;saving.value = true;error.value = '';let accepted = false;
  const context = operationContext(), mainAgentId = props.host.mainAgentId,metadataAgentId=rename.value?.editAgent??baseline.value.agentId??'';let toolId=baseline.value.id;
  const accept = (value: ToolSettings) => { if (current !== request || current.signal.aborted) return false;baseline.value = value;accepted = true;return true; };
  try {
    if(nameChanged.value&&!rename.value){if(!module.value||!canRename.value)throw new Error('Only uploaded module exports support API name editing.');rename.value=renameJournal(module.value,baseline.value,apiName.value.trim());}
    if(rename.value){beginToolWrite(context,{id:toolId,moduleName:module.value?.module_name,stage:'rename'});const result=await runRename(rename.value,props.repository,context,metadataAgentId!,current.signal);if(!accept(result))return;toolId=result.id;renamePartial.value=false;renameReconciled.value=false;}
    if(rename.value)finishToolWrite(context,props.tool.id);
    const patch = metadataEditable.value ? toolMetadataPatch(baseline.value, draft.value) : null;
    if (patch) {
      beginToolWrite(context,{id:toolId,stage:'metadata',expected:{...(Object.hasOwn(patch,'description')?{description:patch.description??''}:{}),...(Object.hasOwn(patch,'group')?{group:patch.group??null}:{}),...(patch.tags?{tags:patch.tags}:{})},minimumRevision:patch.expected_revision+1});const result = await props.repository.updateTool(context, metadataAgentId!, toolId, patch, current.signal);finishToolWrite(context,toolId);if (!accept(result)) return;
      Object.assign(draft.value, { description: result.description, group: result.group ?? '', tags: result.tags.join(', ') });
    }
    if (approvalEditable.value && draft.value.requiresApproval !== baseline.value.requiresApproval) {
      beginToolWrite(context,{id:toolId,stage:'approval',expected:{requiresApproval:draft.value.requiresApproval}});const result = await props.repository.setToolApproval(context, mainAgentId!, toolId, draft.value.requiresApproval, current.signal);finishToolWrite(context,toolId);if (!accept(result)) return;
      draft.value.requiresApproval = result.requiresApproval;
    }
    if (metadataEditable.value && draft.value.enabled !== baseline.value.enabled) {
      beginToolWrite(context,{id:toolId,stage:'availability',expected:{enabled:draft.value.enabled}});const result = await props.repository.setToolAvailability(context, toolId, draft.value.enabled, current.signal);finishToolWrite(context,toolId);if (!accept(result)) return;
      draft.value.enabled = result.enabled;
    }
    if(rename.value){await props.maintained(toolId);if(current!==request||current.signal.aborted)return;rename.value=null;}else await refresh();mode.value = 'view';
  } catch (reason) {
    if (current !== request || current.signal.aborted) return;
    if(reason instanceof ToolsOperationError&&reason.status!==202&&(!rename.value||!rename.value.accepted.length&&!rename.value.uncertain))finishToolWrite(context,toolId);previousOutcome.value=Boolean(pendingToolWrite(context,toolId));readOnly.value = reason instanceof ToolsOperationError && reason.status === 403;
    conflict.value = reason instanceof ToolsOperationError && [409, 202].includes(reason.status);
    renamePartial.value=Boolean(rename.value&&(rename.value.accepted.length||rename.value.uncertain));renameReconciled.value=false;
    error.value = (renamePartial.value?'Rename partially completed. Reconcile the module and assignments before retrying. ':'')+(reason instanceof ToolsOperationError && reason.status === 409 ? 'This tool changed elsewhere. Reload current values before saving.' : reason instanceof Error ? reason.message : 'Could not save tool settings.');
    if (accepted&&!rename.value) await refresh();
  } finally { if (current === request && !current.signal.aborted) { busy.value = false;saving.value = false;await nextTick();if (current === request && mode.value === 'view' && document.activeElement === document.body) editButton.value?.focus(); } }
}
async function reconcileName(){if(!rename.value||busy.value||!props.host)return;const current=request=new AbortController();busy.value=true;try{await reconcileRename(rename.value,props.repository,operationContext(),rename.value.editAgent,current.signal);if(current!==request||current.signal.aborted)return;renameReconciled.value=true;conflict.value=false;error.value='Rename partially completed. Verified current source and assignments; retry only the remaining stages.';}catch(reason){if(current===request&&!current.signal.aborted)error.value='Rename partially completed. '+(reason instanceof Error?reason.message:'Readback failed.');}finally{if(current===request&&!current.signal.aborted)busy.value=false;}}
async function openDelete(trigger: HTMLButtonElement){if(!canDelete.value)return;deleteButton.value=trigger;request?.abort();const current=request=new AbortController();busy.value=true;error.value='';try{const tool=await props.repository.retrieveTool(operationContext(),props.tool.toolInfo!.agentId??'',props.tool.id,current.signal);if(current!==request||current.signal.aborted)return;deletion.value=deleteJournal(tool,module.value);deleteError.value='';deletePartial.value=false;deleteReconciled.value=false;deleteOpen.value=true;}catch(reason){if(current===request&&!current.signal.aborted)error.value=reason instanceof Error?reason.message:'Could not load deletion impact.';}finally{if(current===request&&!current.signal.aborted)busy.value=false;}}
function closeDelete(){if(busy.value||deletePartial.value)return;deleteOpen.value=false;deletion.value=null;}
async function removeTool(){if(!deletion.value||!props.host||busy.value||deletePartial.value&&!deleteReconciled.value)return;const current=request=new AbortController();busy.value=true;deleteError.value='';try{beginToolWrite(operationContext(),{id:props.tool.id,moduleName:module.value?.module_name,stage:'delete'});await runDeletion(deletion.value,props.repository,operationContext(),current.signal);finishToolWrite(operationContext(),props.tool.id);if(current!==request||current.signal.aborted)return;await props.maintained(null);}catch(reason){if(current!==request||current.signal.aborted)return;deletePartial.value=Boolean(deletion.value.accepted.length||deletion.value.uncertain);if(!deletePartial.value&&reason instanceof ToolsOperationError&&reason.status!==202)finishToolWrite(operationContext(),props.tool.id);deleteReconciled.value=false;deleteError.value=(deletePartial.value?'Deletion partially completed. Reconcile before retrying. ':'')+(reason instanceof Error?reason.message:'Deletion failed.');}finally{if(current===request&&!current.signal.aborted)busy.value=false;}}
async function reconcileDelete(){if(!deletion.value||!props.host||busy.value)return;const current=request=new AbortController();busy.value=true;try{await reconcileDeletion(deletion.value,props.repository,operationContext(),current.signal);if(current!==request||current.signal.aborted)return;if(deletion.value.complete){finishToolWrite(operationContext(),props.tool.id);await props.maintained(null);return;}deleteReconciled.value=true;deleteError.value='Deletion partially completed. Current assignments verified; retry only the remaining stages.';}catch(reason){if(current===request&&!current.signal.aborted)deleteError.value='Deletion partially completed. '+(reason instanceof Error?reason.message:'Readback failed.');}finally{if(current===request&&!current.signal.aborted)busy.value=false;}}
function close(){if(!busy.value&&!renamePartial.value&&!deletePartial.value)emit('close');}
async function openTest(){if(testing.value){testingPanel.value?.focusHeading();return;}if(!props.host||!toolRunAgent(props.tool.toolInfo,props.host))return;testing.value=true;await nextTick();await new Promise<void>(resolve=>requestAnimationFrame(()=>resolve()));if(testing.value)testingPanel.value?.focusHeading();}
async function closeTest(){if(!testing.value||testingPanel.value?.busy)return;testing.value=false;await nextTick();testButton.value?.focus({preventScroll:true});}
defineExpose({ focusHeading: () => heading.value?.focus({ preventScroll: true }),requestClose:close,prepareDeletionClose:async()=>{deleteOpen.value=false;await nextTick();},busy:computed(()=>busy.value||Boolean(testingPanel.value?.busy)),dirty });
</script>

<template>
  <ToolDetailsDrawer :identity="tool" ref="drawer" :title="tool.name" :tool-id="tool.id" :testing="testing" :editing="mode === 'edit'"
    :return-focus="returnFocus" :detail="{
      description: baseline?.description ?? tool.description,
      availability: { label: tool.enabled ?? 'Unknown', tone: tool.enabled === 'Enabled' ? 'success' : 'neutral' },
      source: tool.toolInfo ? sourceLabel : undefined, group: tool.group,
      schema: loadedInputSchema ?? tool.toolInfo?.inputSchema, schemaLoading: inputSchemaLoading, schemaError: inputSchemaError,
    }"
    @close="close" @close-test="closeTest" @retry-schema="loadInputSchema">
    <template #actions><div class="tool-panel-actions">
      <AcornButton v-if="canEdit && mode === 'view' && !testing" variant="secondary" size="sm"><button ref="editButton" type="button" @click="edit">Edit tool</button></AcornButton>
      <AcornButton v-if="host?.permissions.execute && tool.toolInfo && mode === 'view'" variant="secondary" size="sm">
        <button ref="testButton" :aria-expanded="testing" type="button" :disabled="!toolRunAgent(tool.toolInfo, host)" :aria-describedby="!toolRunAgent(tool.toolInfo, host) ? 'tool-test-unavailable' : undefined" @click="openTest">Configure tool test</button>
      </AcornButton>
      <DrawerDeleteMenu v-if="offersDelete && mode !== 'edit'" label="Delete tool"
        :disabled-reason="deleteDisabledReason"
        @select="openDelete" />
    </div></template>
    <template v-if="mode !== 'view'" #editor>
      <DrawerRegion><AcornStack class="tools-content-stack">
        <AcornText v-if="error" size="sm" role="alert"><p>{{ error }}</p></AcornText>
        <AcornText v-if="host?.permissions.approval && !host.mainAgentId" size="sm"><p>Require Approval is unavailable because this workspace has no MainAgent.</p></AcornText>
        <template v-if="refreshError"><AcornText size="sm" role="alert"><p>Tool settings were saved, but the list could not be refreshed.</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" :disabled="busy" @click="refresh">Retry tool refresh</button></AcornButton></template>
        <template v-if="mode === 'loading'"><AcornLoadingIndicator aria-hidden="true" /><AcornText size="sm" role="status"><p>Loading current tool values…</p></AcornText></template>
        <template v-else-if="mode === 'edit' && baseline && configuration">
          <AcornInformationList v-if="!metadataEditable"><dl><div><dt>Description</dt><dd>{{ baseline.description }}</dd></div><div><dt>Group</dt><dd>{{ baseline.group || 'None' }}</dd></div><div><dt>Availability</dt><dd>{{ baseline.enabled ? 'Enabled' : 'Disabled' }}</dd></div></dl></AcornInformationList>
          <AcornForm layout="horizontal" control-size="md">
            <form data-acorn-settings-widths id="tool-settings-form" ref="settingsForm" @submit.prevent="save">
              <fieldset class="agent-form-fields" :disabled="busy || readOnly || renamePartial"><legend class="sr-only">Tool settings</legend>
                <AcornStack gap="--acorn-space-lg">
                  <SettingsSection title="Workspace settings" variant="card" :heading-level="3">
                    <AcornConfigurationForm v-if="workspaceConfiguration?.fields.length" :configuration="workspaceConfiguration" mode="edit" layout="sectioned" @configuration-change="change" />
                  </SettingsSection>
                  <SettingsSection title="Tool definition" variant="card" :heading-level="3">
                    <div data-acorn-settings-rows>
                      <AcornInput><AcornFormField label="API name" :help-text="canRename ? undefined : 'API names are source-controlled. An editable uploaded module export is required.'">
                        <input :value="apiName" :disabled="!canRename" @input="apiName=($event.target as HTMLInputElement).value" />
                      </AcornFormField></AcornInput>
                      <AcornConfigurationForm v-if="metadataEditable && definitionConfiguration?.fields.length" :configuration="definitionConfiguration" mode="edit" layout="wide" @configuration-change="change" />
                    </div>
                  </SettingsSection>
                </AcornStack>
              </fieldset>
            </form>
          </AcornForm>
          <AcornButton v-if="conflict" variant="secondary" size="sm"><button type="button" :disabled="busy" @click="edit">Reload current values</button></AcornButton>
          <template v-if="renamePartial"><AcornButton v-if="!renameReconciled" variant="secondary" size="sm"><button type="button" :disabled="busy" @click="reconcileName">Reconcile rename</button></AcornButton><AcornButton v-else variant="primary" size="sm"><button type="button" :disabled="busy" @click="save">Retry remaining rename</button></AcornButton></template>
        </template>
        <DrawerDeleteMenu v-if="mode === 'edit' && offersDelete" label="Delete tool"
          :disabled-reason="deleteDisabledReason"
          @select="openDelete" />
      </AcornStack></DrawerRegion>
    </template>
    <template #status>
          <AcornText v-if="error" size="sm" role="alert"><p>{{ error }}</p></AcornText>
                    <AcornText v-if="host?.permissions.approval && !host.mainAgentId" size="sm"><p>Require Approval is unavailable because this workspace has no MainAgent.</p></AcornText>
                    <template v-if="refreshError"><AcornText size="sm" role="alert"><p>Tool settings were saved, but the list could not be refreshed.</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" :disabled="busy" @click="refresh">Retry tool refresh</button></AcornButton></template>
    </template>
    <template #before-parameters>
        <AcornText v-if="host?.permissions.execute && tool.toolInfo && !toolRunAgent(tool.toolInfo, host)" size="sm" tone="secondary"><p id="tool-test-unavailable">No agent is available to run this tool.</p></AcornText>
    </template>
                    <template v-if="moduleLoading"><AcornLoadingIndicator aria-hidden="true"/><AcornText role="status" size="sm"><p>Loading module source…</p></AcornText></template>
                    <div v-else-if="moduleError"><AcornText role="alert" size="sm"><p>{{ moduleError }}</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="loadModule">Retry module source</button></AcornButton></div>
                    <ToolModuleSection v-else-if="module" :module="module" :can-manage="Boolean(host?.permissions.manage)" :busy="busy" @edit="(source, draft) => emit('open-module', source, draft)" />
    <template #dialogs>
      <AcornConfirmationDialog :open="deleteOpen" :final-focus-element="deleteButton" hide-header-close @confirmation-action="$event.detail.action==='confirm'?removeTool():closeDelete()"><section data-acorn-confirmation-dialog-content class="tool-delete-dialog"><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Delete tool</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornStack><AcornText size="sm"><p>Delete {{ tool.name }}?</p></AcornText><AcornText size="sm"><p data-acorn-confirmation-dialog-message>{{ deleteDescription }}</p></AcornText><AcornText v-if="dirty" size="sm"><p>Unsaved changes will also be discarded.</p></AcornText><AcornText v-if="deleteError" size="sm" role="alert"><p>{{ deleteError }}</p></AcornText><AcornButton v-if="deletePartial && !deleteReconciled" variant="secondary" size="sm"><button type="button" :disabled="busy" @click="reconcileDelete">Reconcile deletion</button></AcornButton></AcornStack></AcornBox></div><footer class="tool-settings-actions"><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel :disabled="busy || deletePartial">Cancel</button></AcornButton><AcornButton variant="destructive" size="sm" :loading="busy"><button type="button" data-acorn-confirmation-dialog-confirm :disabled="busy || deletePartial && !deleteReconciled">{{ deleteReconciled ? 'Retry remaining deletion' : 'Delete tool' }}</button></AcornButton></footer></section></AcornConfirmationDialog>
    </template>
      <template #save-bar><UnsavedChangesFooter placement="drawer" save-label="Save tool settings" clear-label="Discard tool changes" :visible="mode === 'edit' && (dirty || saving || renamePartial || previousOutcome)" form="tool-settings-form" :busy="saving" :disabled="busy || !dirty || readOnly || conflict || renamePartial" :clear-disabled="busy || renamePartial || previousOutcome" :save-reason="error || undefined" :return-focus="heading" @clear="clear" /></template>
    <template #companion>
      <ToolTestingPanel v-if="testing && host" ref="testingPanel" :open="testing" :tool="tool"
        :host="host" :repository="repository" :context-key="contextKey" @close="closeTest" />
    </template>
  </ToolDetailsDrawer>
</template>

<style scoped>
.tool-panel-actions { display: flex; align-items: center; gap: var(--acorn-space-sm); }
</style>
