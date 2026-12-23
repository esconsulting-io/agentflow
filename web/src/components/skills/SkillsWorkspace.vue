<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import { holdStartupWhile } from "../../composables/startup-readiness";
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue';
import { AcornLoadingIndicator, AcornButton, AcornEmptyState, AcornInlineAlert, AcornMenu, AcornMenuItem, AcornStack, AcornTooltip } from '@es-agentflow/acorn-ui-vue';
import type { CollectionAction, CollectionActionPresentation, CollectionActionRenderer, MenuSelectDetail } from '@es-agentflow/acorn-ui-vue';
import ResourceCatalogCollection from '../catalogs/ResourceCatalogCollection.vue';
import AppIcon from '../AppIcon.vue';
import FileDropDialog from '../FileDropDialog.vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import { readSkillsImportFiles, SkillsImportError } from '../../lib/skills-import';
import { prepareSkillsDraft, skillsDraft, skillsDraftDirty } from '../../lib/skills-draft';
import type { SkillsDraft, SkillsEditorView } from '../../lib/skills-draft';
import { createDemoSkillsRepository } from '../../lib/demo-skills-repository';
import { createSkillsSaveController } from '../../lib/skills-save-controller';
import type { SkillsRepository } from '../../lib/skills-repository';
import { skillsCatalogColumns, skillsSearchValues } from '../../lib/skills';
import type { WorkspaceContext } from '../../lib/workspace-scope';
import type { SkillsCompanionView, SkillsDetail, SkillsRecord } from '../../lib/skills';
import {skillsAvailabilityTarget,skillsAvailabilityBinding,SkillsAvailabilityError} from '../../lib/skills-availability';
import {contextLabel} from '../../lib/workspace-scope';
import SkillAvailabilitySwitch from './SkillAvailabilitySwitch.vue';
import SkillDeleteFlow from './SkillDeleteFlow.vue';
import{createSkillsDeleteController}from'../../lib/skills-delete-controller';
import{skillsCatalogQuery,retainSkillsCatalogQuery}from'../../lib/skills-return-state';
import{readDemoSkillsAccess,noSkillsPermissions}from'../../lib/skills-access';
import type{SkillsAccess}from'../../lib/skills-access';
import{createSkillsLeaveController,skillsActiveElement}from'../../lib/skills-leave';
import SkillLeaveFlow from'./SkillLeaveFlow.vue';

const props = defineProps<{ context: WorkspaceContext; repository?:SkillsRepository }>();
const emit = defineEmits<{ 'create-chat': [source: HTMLButtonElement]; import: [source: HTMLButtonElement] }>();
const repository = computed(() => props.repository ?? createDemoSkillsRepository(props.context));
const access=shallowRef<SkillsAccess>({state:'checking',permissions:noSkillsPermissions()}),permissions=computed(()=>access.value.permissions),accessReady=computed(()=>access.value.state==='ready');
const canAuthoring=computed(()=>accessReady.value&&permissions.value.create&&permissions.value.authoring);
const accessTitle=computed(()=>({'target-selection':'Choose a workspace',checking:'Checking workspace',provisioning:'Preparing workspace',unavailable:'Skills unavailable',denied:'Skills access denied',ready:'Skills'}[access.value.state]));
const accessPending = ref(false);
const backgroundRevalidating = ref(false);
const catalogCollection = ref<InstanceType<typeof ResourceCatalogCollection> | null>(null);
let accessRequest:AbortController|null=null;
async function loadAccess(silent=false, force=false){
  accessRequest?.abort();
  const token=accessRequest=new AbortController(),context=props.context,owner=repository.value;
  if(silent){backgroundRevalidating.value=true;}
  else{accessPending.value=true;access.value={state:'checking',permissions:noSkillsPermissions()};if(owner.mode==='sdk'&&owner.openWorkspace&&!force)backgroundRevalidating.value=true;}
  try{
    if(owner.mode==='sdk'&&owner.openWorkspace&&!force){
      const result=await owner.openWorkspace(token.signal);
      if(accessRequest===token&&!token.signal.aborted&&repository.value===owner){
        access.value=result.access;
        if(result.access.state==='ready'){
          if(result.rows!==undefined){
            if(catalogCollection.value){
              owner.consumeInitialList?.();
              catalogCollection.value.adoptRecords(result.rows);
            }
          }else if(result.listError){
            if(!catalogCollection.value)await nextTick();
            if(accessRequest===token&&!token.signal.aborted&&repository.value===owner)catalogCollection.value?.failLoad();
          }
        }
      }
      return;
    }
    const result=await(owner.mode==='sdk'?owner.readAccess?owner.readAccess(token.signal):Promise.reject(Error('Skills access adapter unavailable.')):readDemoSkillsAccess(context,token.signal));
    if(accessRequest===token&&!token.signal.aborted&&repository.value===owner){
      access.value=result;
      if(silent&&result.state==='ready'){
        const fresh=owner.consumeInitialList?.();
        if(fresh)catalogCollection.value?.adoptRecords(fresh);
      }
    }
  }catch{
    if(accessRequest===token&&!token.signal.aborted&&repository.value===owner&&(access.value.state==='checking'||silent&&owner.mode!=='sdk'))access.value={state:'unavailable',permissions:noSkillsPermissions()};
  }finally{
    if(accessRequest===token){accessPending.value=false;backgroundRevalidating.value=false;}
  }
}
const queryRevision=ref(0),catalogQuery=computed({get(){void queryRevision.value;return skillsCatalogQuery(repository.value.key);},set(value:string){retainSkillsCatalogQuery(repository.value.key,value);queryRevision.value++;}});
const columns = computed(() => skillsCatalogColumns(props.context.path !== null));
const loadRecords = (signal: AbortSignal) => repository.value.list(signal);
const cachedRecords = () => repository.value.cachedList?.() ?? null;
const consumeInitialRecords = () => repository.value.consumeInitialList?.() ?? null;
const createButton = ref<HTMLButtonElement | null>(null);
const actionHost = shallowRef<HTMLElement | null>(null);
const actionState = shallowRef<{ action: CollectionAction; presentation: CollectionActionPresentation } | null>(null);
let createFocusPending=false;
function settleCreateFocus(){if(!createFocusPending||!createButton.value||createButton.value.disabled)return;createFocusPending=false;const active=document.activeElement;if(active===document.body||active===createButton.value||active?.id==='agents-page-heading')createButton.value.focus({preventScroll:true});}
function focusCreate(){createFocusPending=true;void nextTick().then(settleCreateFocus);}
const importOpen = ref(false), importing = ref(false), importError = ref('');
const primaryAction = computed<CollectionAction>(() => ({ id: 'create-skill', label: 'Create', pending: importing.value, disabled: importing.value || changesLocked.value || !permissions.value.create, disabledReason: importing.value ? 'Importing skill…' : changesLocked.value ? 'Finish checking the current change before creating another skill.' : !permissions.value.create?'You don’t have permission to create skills in this workspace.':undefined }));
const companion = shallowRef<SkillsCompanionView | null>(null);
const closing = ref(false);
const panelOpen = computed(() => companion.value !== null && !closing.value), panelLabel = computed(() => companion.value?.title ?? 'Skill');
const listRevision = ref(0);
const availability=shallowRef<{record:SkillsRecord;owner:SkillsRepository;target:ReturnType<typeof skillsAvailabilityTarget>;label:string;enabled:boolean;reset:boolean;source:HTMLElement;phase:'confirm'|'pending'|'rejected'|'unconfirmed'|'checking';error:string}|null>(null);
const restoreAvailability=ref('');
const availabilityLocked=computed(()=>Boolean(availability.value&&['pending','unconfirmed','checking'].includes(availability.value.phase)));
const saveController = createSkillsSaveController({repository:()=>repository.value,view:()=>companion.value,open:()=>panelOpen.value,setView:view=>{companion.value=view;},ready:readyView,editor:makeEditor,invalidate:()=>listRevision.value++});
const deletedFocus=ref<{contextKey:string;id:string}|null>(null);
const deleteController=createSkillsDeleteController({repository:()=>repository.value,view:()=>companion.value,open:()=>panelOpen.value,locked:()=>saveController.locked.value||availabilityLocked.value||!accessReady.value||!permissions.value.delete,setView:view=>{companion.value=view;},confirmed(rows,id,name){
  const sorted=[...rows].sort((a,b)=>a.name.localeCompare(b.name)||a.id.localeCompare(b.id)),next=sorted.find(row=>row.name.localeCompare(name)>0)??sorted.at(-1);
  deletedFocus.value=next?{contextKey:repository.value.key,id:next.id}:null;
  closePanel(true);restoreFocus=true;listRevision.value++;
}});
const changesLocked=computed(()=>saveController.locked.value||availabilityLocked.value||deleteController.locked.value);
const canImport = computed(() => accessReady.value && permissions.value.create && !changesLocked.value && !importing.value);
const editorDirty = computed(() => {
  const editor = companion.value?.editor;
  return Boolean(editor && (editor.hasPendingInput || skillsDraftDirty(editor.draft, editor.baseline)));
});
const requiresLeaveGuard=computed(()=>changesLocked.value||editorDirty.value),contextBlocked=changesLocked;
const leaveController=createSkillsLeaveController({owner:()=>JSON.stringify([repository.value.key,companion.value?.editor?.token]),dirty:()=>editorDirty.value,blocked:()=>changesLocked.value,name:()=>companion.value?.editor?.draft.name||companion.value?.title||'this skill',discard(){const view=companion.value;if(view?.editor)companion.value={...view,editor:undefined};}});
async function requestWorkspaceLeave(action:()=>void|Promise<void>,source?:HTMLElement){if(availability.value?.phase==='confirm')await cancelAvailability();if(deleteController.operation.value?.phase==='confirm')await deleteController.cancel();return leaveController.request(action,source);}
let detailRequest: AbortController | null = null, returnTarget: HTMLElement | null = null, initialTarget: HTMLElement | null = null, restoreFocus = false;
let importRequest: AbortController | null = null, editRequest: AbortController | null = null, importSequence = 0, editorSequence = 0;
async function selectRecord(record: SkillsRecord, source: HTMLElement) {
  if(!accessReady.value||!permissions.value.read)return;retireImport();
  if(companion.value?.editor&&companion.value.id===record.id)return;
  await leaveController.request(()=>selectRecordNow(record,source),source);
}
async function selectRecordNow(record: SkillsRecord, source: HTMLElement) {
  if (changesLocked.value) return;
  if (!panelOpen.value) initialTarget = source;
  returnTarget = source;restoreFocus = false;
  if (source.isConnected) source.focus({ preventScroll: true });
  await loadDetail(record.id, record.name);
}
async function loadDetail(id: string, title: string) {
  editRequest?.abort();editRequest = null;
  detailRequest?.abort();const current = detailRequest = new AbortController(), owner = repository.value;
  closing.value = false;
  const readFile = (path: string, signal: AbortSignal) => owner.content(id, path, signal);
  companion.value = { id, title, contextKey: owner.key, state: 'loading', detail: null, readFile };
  try {
    const detail = await owner.retrieve(id, current.signal);
    if (detailRequest !== current || current.signal.aborted || owner.key !== repository.value.key) return;
    companion.value = readyView(detail,owner);
  } catch {
    if (detailRequest === current && !current.signal.aborted && owner.key === repository.value.key) companion.value = { id, title, contextKey: owner.key, state: 'error', detail: null, readFile };
  }
}
function ownsCompanionFocus(source:Element|null){
  for(let element=source;element;){
    if(element.closest('acorn-panel[label="Skill details"], acorn-panel[label="Skill editor"], [data-skill-import]'))return true;
    const root=element.getRootNode();element=root instanceof ShadowRoot?root.host:null;
  }
  return false;
}
function performClosePanel(force = false, source:HTMLElement|null = skillsActiveElement()) {
  if (!panelOpen.value || (!force && changesLocked.value)) return;
  const restore = source === document.body || ownsCompanionFocus(source);
  restoreFocus = restore;
  retireImport();detailRequest?.abort();detailRequest = null;editRequest?.abort();editRequest = null;closing.value = true;
}
function closePanel(force=false){const source=skillsActiveElement();if(force)performClosePanel(true,source);else void leaveController.request(()=>performClosePanel(false,source),source);}
async function afterDetailClose(fallback?: HTMLElement | null) {
  if (panelOpen.value) return;
  const target = returnTarget, first = initialTarget, recover = restoreFocus;
  returnTarget = null;initialTarget = null;restoreFocus = false;
  companion.value = null;closing.value = false;
  await nextTick();
  if (panelOpen.value || !recover) return;
  const active = document.activeElement;
  if (active !== document.body && active !== first && active !== target && active !== fallback && !(active instanceof HTMLElement && active.closest('acorn-panel[label="Skill details"], [data-skill-import]'))) return;
  if (target?.isConnected && target.getClientRects().length && !target.closest('[inert],[hidden]')) target.focus({ preventScroll: true });
  else fallback?.focus({ preventScroll: true });
}
function retryDetail() { if (panelOpen.value && companion.value) void loadDetail(companion.value.id, companion.value.title); }
watch(repository, (owner,_previous,cleanup) => { leaveController.retire();retireImport();importError.value = '';returnTarget = null;initialTarget = null;closePanel(true);const stop=owner.subscribeAccess?.(value=>{if(repository.value===owner)access.value=value;});if(stop)cleanup(stop);const cached=owner.cachedAccess?.()??null;if(cached){access.value=cached;accessPending.value=false;void loadAccess(true);}else void loadAccess(false); },{immediate:true});
watch(changesLocked,locked=>{if(!locked)leaveController.notice.value='';});
watch(canImport,allowed=>{if(!allowed)importOpen.value=false;});
onBeforeUnmount(() => { leaveController.dispose();accessRequest?.abort();accessRequest=null;detailRequest?.abort();detailRequest = null;importRequest?.abort();importRequest = null;editRequest?.abort();editRequest = null; });
defineExpose({ panelOpen, panelLabel, companion, closePanel, retryDetail, afterDetailClose, focusCreate, requiresLeaveGuard, contextBlocked, requestWorkspaceLeave, canAuthoring, createReturnFocus: () => createButton.value });

const renderAction: CollectionActionRenderer = action => {
  if (action.id !== primaryAction.value.id) return null;
  const root = document.createElement('div');
  actionHost.value = root;
  return {
    root,
    update(action, presentation) { actionState.value = { action, presentation };void nextTick().then(settleCreateFocus); },
    dispose() { actionHost.value = null; actionState.value = null; },
  };
};

function chooseCreate(event: CustomEvent<MenuSelectDetail>) {
  if (!createButton.value || actionState.value?.action.disabled || actionState.value?.action.pending) return;
  if (event.detail.value === 'chat' && canAuthoring.value) void leaveController.request(()=>emit('create-chat',createButton.value!),createButton.value);
  if (event.detail.value === 'upload' && canImport.value) void leaveController.request(() => { importOpen.value = canImport.value; }, createButton.value);
}
function retireImport(){importOpen.value=false;importRequest?.abort();importRequest=null;importing.value=false;}
async function importFiles(files: readonly File[]) {
  if (!importOpen.value || !canImport.value) return;
  importOpen.value = false;
  const current = importRequest = new AbortController(), owner = repository.value;
  importing.value = true;importError.value = '';
  try {
    const contents = await readSkillsImportFiles(files);current.signal.throwIfAborted();
    const draft = await owner.importPreview(contents, current.signal);
    if (importRequest !== current || current.signal.aborted || owner.key !== repository.value.key) return;
    importing.value = false;await nextTick();
    if (importRequest !== current || current.signal.aborted || owner.key !== repository.value.key) return;
    returnTarget = createButton.value;if (!panelOpen.value) initialTarget = returnTarget;restoreFocus = false;returnTarget?.focus({ preventScroll: true });closing.value = false;
    detailRequest?.abort();detailRequest = null;
    companion.value = { id: `import-${++importSequence}`, title: 'New skill', contextKey: owner.key, state: 'ready', detail: null, importDraft: draft,
      editor: makeEditor('create', skillsDraft(draft), null, owner.key, null),
      readFile: async (path, signal) => { signal.throwIfAborted();if (!Object.hasOwn(draft.files, path)) throw new Error('File unavailable.');return draft.files[path]!; } };
  } catch (error) {
    if (importRequest === current && !current.signal.aborted && owner.key === repository.value.key) importError.value = error instanceof SkillsImportError ? error.message : 'Could not preview the selected files. Try again.';
  } finally { if (importRequest === current) { importRequest = null;importing.value = false; } }
}
function dismissImportError() { importError.value = '';createButton.value?.focus({ preventScroll: true }); }
function makeEditor(mode: 'create' | 'edit', draft: SkillsDraft, ownerId: string | null, contextKey: string, revision: number | null): SkillsEditorView {
  const token = ++editorSequence;
  const current = () => {
    const view = companion.value, editor = view?.editor;
    if (!view || !editor || !panelOpen.value || editor.token !== token || editor.contextKey !== repository.value.key || editor.busy) return null;
    return { view, editor };
  };
  return { token, mode, ownerId, contextKey, revision, baseline: structuredClone(draft), draft: structuredClone(draft), busy: false, error: '',
    change(patch) {
      const active = current();if (!active) return;
      retireImport();
      const value = { ...active.editor.draft, ...patch, name: mode === 'edit' ? active.editor.baseline.name : patch.name ?? active.editor.draft.name, required_tools: active.editor.baseline.required_tools };
      if (!skillsDraftDirty(value, active.editor.draft)) return;
      companion.value = { ...active.view, editor: { ...active.editor, draft: structuredClone(value), error: active.editor.recovery ? active.editor.error : '' } };
    },
    ...(mode === 'edit' ? { setPendingInput(pending: boolean) {
      const active = current();
      if (active && Boolean(active.editor.hasPendingInput) !== pending) {
        companion.value = { ...active.view, editor: { ...active.editor, hasPendingInput: pending } };
      }
    } } : {}),
    clear() { const active = current();if (active && !active.editor.recovery) companion.value = { ...active.view, editor: { ...active.editor, draft: structuredClone(active.editor.baseline), error: '', hasPendingInput: false } }; },
    close() {
      const active = current();if (!active) return;
      const source=skillsActiveElement();
      void leaveController.request(()=>{
        if (mode === 'create') performClosePanel(false,source);
        else if (active.editor.recovery?.kind === 'conflict') void loadDetail(ownerId!, active.editor.baseline.name);
        else companion.value = { ...active.view, editor: undefined };
      },source);
    },
    save: () => {
      const active = current();
      if (active && !active.editor.hasPendingInput && accessReady.value && (mode === 'create' ? permissions.value.create : permissions.value.update)) {
        void saveController.save(token);
      }
    },
    ...(mode==='edit'&&permissions.value.delete?{remove:(source:HTMLButtonElement)=>deleteController.request(source)}:{}),
  };
}
async function prepareEdit() {
  const view = companion.value;
  if (!accessReady.value||!permissions.value.update||!panelOpen.value || changesLocked.value || view?.state !== 'ready' || !view.detail || !view.edit || view.edit.pending || view.editor) return;
  retireImport();const current = editRequest = new AbortController(), owner = repository.value;
  companion.value = { ...view, edit: { ...view.edit, pending: true, error: '' } };
  try {
    const draft = await prepareSkillsDraft(view.detail, view.readFile, current.signal);
    if (editRequest !== current || current.signal.aborted || !panelOpen.value || companion.value?.id !== view.id || repository.value.key !== owner.key) return;
    companion.value = { ...view, editor: makeEditor('edit', draft, view.id, owner.key, view.detail.revision) };
  } catch {
    if (editRequest === current && !current.signal.aborted && companion.value?.id === view.id && repository.value.key === owner.key) companion.value = { ...view, edit: { ...view.edit, pending: false, error: 'Unable to edit skill. Try again.' } };
  } finally { if (editRequest === current) editRequest = null; }
}
function readyView(detail: SkillsDetail, owner: SkillsRepository): SkillsCompanionView {
  return {id:detail.id,title:detail.name,contextKey:owner.key,state:'ready',detail,readFile:(path,signal)=>owner.content(detail.id,path,signal),
    ...(detail.source === 'User' && detail.editable !== false && permissions.value.update ? {edit:{pending:false,error:'',start:()=>{void prepareEdit();}}}:{}),
    ...(!permissions.value.update?{readOnlyReason:'You don’t have permission to edit skills in this workspace.'}:{})};
}
function requestAvailability(record:SkillsRecord,source:HTMLElement,value:boolean|null){
 if(!accessReady.value||!permissions.value.availability||!record.id||availability.value||changesLocked.value||companion.value?.editor)return;
 availability.value={record:structuredClone(record),owner:repository.value,target:skillsAvailabilityTarget(props.context),label:contextLabel(props.context),enabled:value??record.availabilitySource?.parent?.enabled??record.available,reset:value===null,source,phase:'confirm',error:''};
 void changeAvailability();
}
async function cancelAvailability(){const operation=availability.value;if(operation?.phase!=='confirm')return;availability.value=null;await nextTick();if(operation.source.isConnected)operation.source.focus({preventScroll:true});}
async function changeAvailability(){
 const operation=availability.value;if(!operation||!['confirm','rejected'].includes(operation.phase))return;
 availability.value={...operation,phase:'pending',error:''};
 try{const signal=new AbortController().signal;
 const bindingId=operation.record.availabilitySource?.localResourceId??operation.record.id;
 if(operation.reset){
  if(!operation.owner.resetAvailability||!operation.record.availabilitySource?.local)throw Error('No override to reset.');
  await operation.owner.resetAvailability(bindingId,signal);
 }else if(operation.target.path.length)await operation.owner.upsertBinding(skillsAvailabilityBinding(operation.target,bindingId,operation.enabled),signal);else await operation.owner.setEnabled(operation.record.id,operation.enabled,signal);}
 catch(error){availability.value={...operation,phase:error instanceof SkillsAvailabilityError&&error.outcome==='rejected'?'rejected':'unconfirmed',error:error instanceof SkillsAvailabilityError&&error.outcome==='rejected'?'Unable to change availability. Retry the original target when ready.':'Couldn’t confirm availability. Check the original target before trying another change.'};return;}
 await checkAvailability();
}
async function checkAvailability(){
 const operation=availability.value;if(!operation||!['pending','unconfirmed'].includes(operation.phase))return;
 availability.value={...operation,phase:'checking',error:''};
 try{
  const signal=new AbortController().signal,[rows,detail]=await Promise.all([operation.owner.list(signal),operation.owner.retrieve(operation.record.id,signal)]);
  const saved=rows.find(row=>row.id===operation.record.id);
  if(!saved||saved.available!==detail.available||(operation.reset?saved.availabilitySource?.local!==false||detail.availabilitySource?.local!==false:saved.available!==operation.enabled||saved.availabilitySource?.parent&&!saved.availabilitySource.local))throw new Error('Independent availability differs.');
  if(repository.value.key===operation.owner.key){
   if(companion.value?.id===detail.id&&companion.value.contextKey===operation.owner.key&&!companion.value.editor)companion.value=readyView(detail,operation.owner);
   restoreAvailability.value=operation.record.id;listRevision.value++;
  }
  availability.value=null;
 }catch{availability.value={...operation,phase:'unconfirmed',error:'Couldn’t confirm availability. Check the original target before trying another change.'};}
}
function recordReady(record:SkillsRecord,source:HTMLElement){
 if(deletedFocus.value?.id!==record.id||deletedFocus.value.contextKey!==repository.value.key)return;
 const target=source.closest('tr')?.querySelector<HTMLElement>('[data-resource-catalog-open]');
 if(target){deletedFocus.value=null;target.focus({preventScroll:true});}
}
holdStartupWhile(() => accessPending.value);
</script>

<template>
 <template v-if="accessReady">
  <ResourceCatalogCollection ref="catalogCollection" v-model:search-query="catalogQuery" section="skills" details-available :data-key="JSON.stringify([repository.key,listRevision])" :load-records="loadRecords" :cached-records="cachedRecords" :consume-initial-records="consumeInitialRecords" :defer-initial-load="backgroundRevalidating" :columns="columns" :search-values="skillsSearchValues" :primary-action="primaryAction" :render-action="renderAction" :activatable="!changesLocked" :selected-id="companion?.id" @select-record="selectRecord">
    <template #availability="{record}"><SkillAvailabilitySwitch :record="record" :disabled="Boolean(!permissions.availability || availability && (availability.record.id !== record.id || availability.phase !== 'confirm') || changesLocked || companion?.editor)" :disabled-reason="!permissions.availability?'You don’t have permission to change Skills availability in this workspace.':changesLocked?'Finish checking the current skill change first.':companion?.editor?'Close the skill editor before changing availability.':undefined" :restore="restoreAvailability === record.id" @request="requestAvailability" @restored="restoreAvailability = ''" @ready="recordReady" /></template>
    <template #scope="{record}">{{ (record as SkillsRecord).availabilitySource?.createdIn || 'Tenant' }}</template>
  </ResourceCatalogCollection>
  <SkillLeaveFlow v-if="leaveController.confirmation.value" :name="leaveController.confirmation.value.name" :return-target="leaveController.confirmation.value.source" @decide="leaveController.decide($event)" />
  <AcornInlineAlert v-if="leaveController.notice.value" tone="warning" announcement="polite"><div data-acorn-inline-alert-message>{{leaveController.notice.value}}</div></AcornInlineAlert>
  <AcornLoadingIndicator v-if="availabilityLocked" variant="spinner" aria-label="Checking availability" />
  <AcornInlineAlert v-if="availability?.error" :tone="availability.phase === 'rejected' ? 'critical' : 'warning'" announcement="assertive"><div data-acorn-inline-alert-message><p>{{availability.record.name}} — {{availability.label}}: {{availability.error}}</p></div><div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" :disabled="availability.phase === 'checking'" @click="availability.phase === 'rejected' ? changeAvailability() : checkAvailability()">{{availability.phase === 'rejected'?'Retry availability':'Check availability'}}</button></AcornButton></div></AcornInlineAlert>
  <AcornInlineAlert v-if="saveController.operation.value && ['unconfirmed','checking'].includes(saveController.operation.value.phase) && (!companion?.editor || companion.contextKey !== saveController.operation.value.intent.contextKey)" tone="warning" announcement="polite"><div data-acorn-inline-alert-message>A save for {{ saveController.operation.value.intent.canonicalName }} needs confirmation in its original workspace.</div><div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" :disabled="saveController.operation.value.phase === 'checking'" @click="saveController.check()">Check saved state</button></AcornButton></div></AcornInlineAlert>
  <SkillDeleteFlow v-if="deleteController.operation.value && ['confirm','pending','checking'].includes(deleteController.operation.value.phase)" :name="deleteController.operation.value.name" :busy="deleteController.operation.value.phase !== 'confirm'" :return-target="deleteController.operation.value.source" @confirm="deleteController.confirm()" @cancel="deleteController.cancel()" />
  <AcornInlineAlert v-if="deleteController.operation.value?.phase === 'unconfirmed' && (!companion?.editor || companion.contextKey !== deleteController.operation.value.owner.key)" tone="warning" announcement="assertive"><div data-acorn-inline-alert-message>Deletion of {{deleteController.operation.value.name}} needs confirmation in its original workspace.</div><div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="deleteController.check()">Check deletion</button></AcornButton></div></AcornInlineAlert>
  <FileDropDialog :open="importOpen && canImport" title="Upload skill" description="Drop a skill’s Markdown, text, JSON or YAML files here to review before saving." accept=".md,.txt,.json,.yaml,.yml" :return-focus="createButton" @close="importOpen=false" @select="importFiles" />
  <AcornInlineAlert v-if="importError" tone="critical" announcement="assertive">
    <div data-acorn-inline-alert-message><AcornHeading size="sm"><h3>Unable to import skill</h3></AcornHeading><AcornText size="sm"><p>{{ importError }}</p></AcornText></div>
    <div data-acorn-inline-alert-actions><AcornButton variant="ghost" size="sm"><button type="button" aria-label="Dismiss import error" @click="dismissImportError">Dismiss</button></AcornButton></div>
  </AcornInlineAlert>
  <Teleport v-if="actionHost && actionState" :to="actionHost">
    <AcornMenu label="Create skill" placement="bottom-end" @menu-select="chooseCreate">
      <AcornTooltip>
        <AcornButton :variant="actionState.presentation.variant" :size="actionState.presentation.size">
          <button ref="createButton" type="button" data-acorn-menu-trigger :disabled="Boolean(actionState.action.disabled || actionState.action.pending)" :aria-description="actionState.action.disabledReason || undefined" :aria-busy="importing || undefined">
            Create<AppIcon name="action.dropdown" data-acorn-button-icon="end" />
          </button>
        </AcornButton>
        <template #content><span>{{ actionState.action.disabledReason ?? '' }}</span></template>
      </AcornTooltip>
      <div data-acorn-menu-content hidden>
        <AcornMenuItem value="chat" :disabled="!canAuthoring"><AppIcon name="action.chat" /><span>Create via chat</span></AcornMenuItem>
        <AcornMenuItem value="upload"><AppIcon name="action.upload" /><span>Upload skill</span></AcornMenuItem>
      </div>
    </AcornMenu>
  </Teleport>
 </template>
 <AcornStack v-else>
  <AcornHeading size="xl"><h2>Skills</h2></AcornHeading>
  <LoadingStatus view v-if="accessPending || access.state==='checking' || access.state==='provisioning'" :message="accessPending ? 'Checking Skills access…' : accessTitle" />
  <AcornEmptyState v-else :value="{
    heading: accessTitle,
    headingLevel: 3,
    description: access.state==='denied'?'You don’t have permission to view Skills in this workspace.':access.state==='target-selection'?'Choose a workspace to manage Skills.':'Skills are unavailable in this workspace.',
  }">
    <template v-if="access.state==='unavailable'||access.state==='denied'" #actions><AcornButton variant="secondary" size="sm"><button type="button" @click="loadAccess(false, true)">Check workspace again</button></AcornButton></template>
  </AcornEmptyState>
 </AcornStack>
</template>
