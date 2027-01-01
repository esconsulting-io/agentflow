<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import { retryRead } from "../../lib/read-recovery";
import { holdStartupWhile } from "../../composables/startup-readiness";
import {computed,nextTick,onBeforeUnmount,onMounted,ref,shallowRef,watch} from 'vue';
import {AcornInlineAlert,AcornStack} from '@es-agentflow/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import ReadFailureAlert from '../ReadFailureAlert.vue';
import SettingsPage from '../settings/SettingsPage.vue';
import {ModelAccessReadError} from '../../lib/model-access-repository.ts';
import {createModelAccessRequests,publishModelAccessEligibility} from '../../lib/model-access-requests.ts';
import type {ModelAccessDomain} from '../../lib/model-access-requests.ts';
import ModelAccessOperationStatus from './ModelAccessOperationStatus.vue';
import type {ModelAccessRepository} from '../../lib/model-access-repository';
import {flattenModelCatalog,providerOptions} from '../../lib/model-access.ts';
import {settleToolsFocus} from '../../lib/tools-focus';
import type {ModelAccessCatalog,ModelAccessConfiguration,ModelAccessHost} from '../../lib/model-access';
import {createModelAccessSource,tenantSourceReadiness} from '../../lib/model-access-source.ts';
import {createModelAccessEmbedding} from '../../lib/model-access-embedding.ts';
import ModelAccessEmbedding from './ModelAccessEmbedding.vue';
import {createModelAccessAvailability} from '../../lib/model-access-availability.ts';
import ModelAccessAvailabilityStatus from './ModelAccessAvailabilityStatus.vue';
import {createModelProviderRemove} from '../../lib/model-access-provider-remove.ts';
import {createModelProviderSave} from '../../lib/model-access-provider-save.ts';
import {createModelAccessProbes} from '../../lib/model-access-probes.ts';
import {createModelProviderDraft} from '../../lib/model-access-provider-draft.ts';
import type {ModelSourceMode} from '../../lib/model-access-source.ts';
import ModelAccessOverview from './ModelAccessOverview.vue';
import ModelAccessProviderDetail from './ModelAccessProviderDetail.vue';
import ModelAccessSource from './ModelAccessSource.vue';
import './model-access.css';
const props=defineProps<{repository:ModelAccessRepository;showTenant?:boolean}>();
const embeddingPolicy=()=>props.repository.embeddingPolicy??'provider-allowlist';
const host=shallowRef<ModelAccessHost|null>(null),config=shallowRef<ModelAccessConfiguration|null>(null),catalog=shallowRef<ModelAccessCatalog|null>(null),state=ref<'loading'|'ready'|'error'|'gated'>('loading');
const authorityEpoch=ref(0),catalogStale=ref(false),catalogRefreshing=ref(false),catalogRefreshError=ref<string|null>(null);
const authority=(value:ModelAccessHost)=>JSON.stringify([value.canManageTenant,value.capabilityEpoch??null,Object.entries(value.capabilities).sort()]);
const contextKey=()=>JSON.stringify([host.value?.tenantId,host.value?.clientEpoch,host.value?.capabilityEpoch??null,authorityEpoch.value]);
const capability=(domain:ModelAccessDomain)=>host.value?.capabilities[domain==='provider-save'?'save':domain==='provider-remove'?'remove':domain]!==false&&Boolean(domain==='provider-save'?props.repository.saveProvider:domain==='provider-remove'?props.repository.removeProvider:domain==='source'?props.repository.setSource:domain==='availability'?props.repository.setAvailability:props.repository.setEmbedding);
const requests=createModelAccessRequests({repository:()=>props.repository,contextKey,tenantId:()=>host.value?.tenantId??'',canManage:()=>!catalogStale.value&&host.value?.canManageTenant===true,capability,accept:(domain,snapshot)=>acceptDomain(domain,snapshot,false)});
const source=createModelAccessSource({embeddingPolicy,config:()=>config.value,catalog:()=>catalog.value,canManage:()=>!catalogStale.value&&!requests.blocks('source')&&host.value?.canManageTenant===true&&!availability.busy.value&&!availability.uncertain.value&&!embedding.busy.value&&!embedding.uncertain.value,contextKey,repository:()=>requests.repository,accept:value=>acceptDomain('source',value)});

const canEditProvider=()=>!catalogStale.value&&!requests.blocked.value&&host.value?.canManageTenant===true&&!embedding.busy.value&&!embedding.uncertain.value&&!source.busy.value&&!source.uncertain.value&&!providerSave.busy.value&&!providerSave.uncertain.value&&!providerRemove.busy.value&&!providerRemove.uncertain.value;
const provider=createModelProviderDraft({embeddingPolicy,config:()=>config.value,catalog:()=>catalog.value,canOpen:()=>host.value?.canManageTenant===true,canEdit:canEditProvider});
const catalogRevision=ref(0);
const probes=createModelAccessProbes({draft:()=>provider.value.value,models:()=>provider.models.value,repository:()=>requests.repository,contextKey,catalogRevision:()=>catalogRevision.value,canManage:()=>!catalogStale.value&&!requests.blocked.value&&host.value?.canManageTenant===true&&!embedding.busy.value&&!embedding.uncertain.value&&!source.busy.value&&!source.uncertain.value,canTest:()=>host.value?.capabilities.test!==false&&Boolean(props.repository.testCredentials),canDiscover:()=>host.value?.capabilities.discovery!==false&&Boolean(props.repository.discoverModels),acceptCatalog:value=>{catalog.value=value;catalogRevision.value++;provider.reconcileModels();publishModelAccessEligibility(host.value?.tenantId??'',['catalog']);}});
const providerSave=createModelProviderSave({embeddingPolicy,draft:()=>provider.value.value,dirty:()=>provider.dirty.value,models:()=>provider.models.value,config:()=>config.value,catalog:()=>catalog.value,repository:()=>requests.repository,contextKey,canManage:()=>host.value?.canManageTenant===true,tenantMode:()=>source.mode.value==='byo',available:()=>capability('provider-save'),blocked:()=>catalogStale.value||requests.blocks('provider-save')||embedding.busy.value||embedding.uncertain.value||source.busy.value||source.uncertain.value||probes.busy.value||providerRemove.busy.value||providerRemove.uncertain.value||availability.busy.value||availability.uncertain.value,beforeSave:probes.clear,accept:value=>acceptDomain('provider-save',value),hydrate:()=>{const id=provider.value.value?.provider;if(id)provider.open(id);}});
const providerRemove=createModelProviderRemove({embeddingPolicy,draft:()=>provider.value.value,config:()=>config.value,catalog:()=>catalog.value,repository:()=>requests.repository,contextKey,canManage:()=>host.value?.canManageTenant===true,tenantMode:()=>source.mode.value==='byo',available:()=>capability('provider-remove'),blocked:()=>catalogStale.value||requests.blocks('provider-remove')||embedding.busy.value||embedding.uncertain.value||source.busy.value||source.uncertain.value||probes.busy.value||providerSave.busy.value||providerSave.uncertain.value||availability.busy.value||availability.uncertain.value,beforeRemove:()=>{probes.clear();providerSave.clear();},reconciled:()=>requests.resolve('provider-remove'),accept:(value,hydrate)=>{acceptDomain('provider-remove',value,hydrate);if(hydrate){const id=provider.value.value?.provider;if(id)provider.open(id);}}});
const availability=createModelAccessAvailability({config:()=>config.value,catalog:()=>catalog.value,repository:()=>requests.repository,contextKey,canManage:()=>host.value?.canManageTenant===true,platformMode:()=>source.mode.value==='platform',available:()=>capability('availability'),blocked:()=>catalogStale.value||requests.blocks('availability')||embedding.busy.value||embedding.uncertain.value||source.busy.value||source.uncertain.value||probes.busy.value||providerSave.busy.value||providerSave.uncertain.value||providerRemove.busy.value||providerRemove.uncertain.value,accept:value=>acceptDomain('availability',value)});
const embedding=createModelAccessEmbedding({config:()=>config.value,catalog:()=>catalog.value,repository:()=>requests.repository,contextKey,canManage:()=>host.value?.canManageTenant===true,available:()=>capability('embedding'),blocked:()=>catalogStale.value||requests.blocks('embedding')||source.busy.value||source.uncertain.value||probes.busy.value||providerSave.busy.value||providerSave.uncertain.value||providerRemove.busy.value||providerRemove.uncertain.value||availability.busy.value||availability.uncertain.value,accept:value=>acceptDomain('embedding',value)});
const refreshError=ref<string|null>(null),conflict=ref(false),navigationNotice=ref<string|null>(null),leaveScope=ref<'provider'|'workspace'>('provider');
const anyDirty=computed(()=>provider.dirty.value||source.dirty.value||embedding.dirty.value||availability.dirty.value);
const sourceSection=ref<InstanceType<typeof ModelAccessSource>|null>(null);
const embeddingSection=ref<InstanceType<typeof ModelAccessEmbedding>|null>(null);
const settingsSaving=ref(false);
const partialSave=ref<'source'|'embedding'|null>(null);
const settingsDirty=computed(()=>source.dirty.value||embedding.dirty.value);
const sourceAvailable=computed(()=>Boolean(props.repository.setSource)&&host.value?.capabilities.source!==false);
const sourceBusy=computed(()=>catalogStale.value||embedding.busy.value||embedding.uncertain.value||source.busy.value||probes.busy.value||providerSave.busy.value||providerSave.uncertain.value||providerRemove.busy.value||providerRemove.uncertain.value||availability.busy.value||availability.uncertain.value);
const settingsLocked=computed(()=>settingsSaving.value||sourceBusy.value||source.uncertain.value||requests.blocked.value);
const canSaveSettings=computed(()=>settingsDirty.value&&!settingsLocked.value&&host.value?.canManageTenant===true&&(!source.dirty.value||sourceAvailable.value)&&(!embedding.dirty.value||embedding.view.value.canSave));
const embeddingEditor=computed(()=>settingsSaving.value?{...embedding.view.value,canEdit:false}:embedding.view.value);
const settingsFooter=computed(()=>({
 visible:state.value==='ready'&&host.value?.canManageTenant===true&&(settingsDirty.value||settingsSaving.value||source.uncertain.value||embedding.uncertain.value),
 busy:settingsSaving.value||source.busy.value||embedding.busy.value,
 disabled:!canSaveSettings.value,
 clearDisabled:settingsLocked.value||!settingsDirty.value,
 message:!settingsSaving.value&&partialSave.value==='source'&&!source.dirty.value&&embedding.dirty.value
  ? 'Model source saved. The embedding model has unsaved changes.'
  : !settingsSaving.value&&partialSave.value==='embedding'&&!embedding.dirty.value&&source.dirty.value
   ? 'Embedding model saved. Model source has unsaved changes.' : undefined,
}));
let settingsFocus: 'source'|'embedding'='source';
const settingsForm=(setting: 'source'|'embedding')=>setting==='source'?sourceSection.value?.formElement:embeddingSection.value?.formElement;
function restoreSettingsFocus(){settingsForm(settingsFocus)?.focus();}
watch(settingsDirty,dirty=>{if(!dirty)partialSave.value=null;});
const localOperationVisible=computed(()=>host.value?.canManageTenant===true&&(source.busy.value||source.uncertain.value||embedding.busy.value||embedding.uncertain.value||availability.busy.value||availability.uncertain.value||providerSave.busy.value||providerSave.uncertain.value||providerRemove.busy.value||providerRemove.uncertain.value));
const pageRecovery=computed(()=>localOperationVisible.value?null:requests.active.value);
watch(()=>[source.uncertain.value,embedding.uncertain.value,availability.uncertain.value,providerSave.uncertain.value,providerRemove.uncertain.value],values=>{if(values.some(Boolean))requests.unconfirmed();},{flush:'sync'});
function acceptDomain(domain:ModelAccessDomain,snapshot:ModelAccessConfiguration,confirmed=true){const fields=domain==='source'?['mode']:domain==='embedding'?['enabled_embedding_models']:domain==='availability'?['disabled_providers','enabled_models','available_chat_models']:['mode','configurations','allowed_models'];const current=config.value;if(current){const next={...current} as unknown as Record<string,unknown>;for(const field of fields)next[field]=structuredClone((snapshot as unknown as Record<string,unknown>)[field]);config.value=next as unknown as ModelAccessConfiguration;}else config.value=snapshot;if(confirmed){requests.confirm(domain);publishModelAccessEligibility(host.value?.tenantId??'',[domain]);conflict.value=false;if(domain==='provider-save'||domain==='provider-remove')void refreshEligibilityCatalog();}}
function blockedLeave(){if(!requests.blocked.value&&!settingsSaving.value)return false;navigationNotice.value='Finish the pending or unconfirmed model access change before leaving.';return true;}
function requestWorkspaceLeave(action:()=>void,returnTarget:HTMLElement|null=null){if(blockedLeave())return;leaveScope.value='workspace';if(anyDirty.value){pendingLeave=action;decisionReturn.value=returnTarget??(document.activeElement instanceof HTMLElement?document.activeElement:null);providerLeaveOpen.value=true;}else action();}
const providerLeaveOpen=ref(false),decisionReturn=shallowRef<HTMLElement|null>(null);
let pendingLeave:(()=>void)|null=null;
const providerReturn=shallowRef<HTMLButtonElement|null>(null);
function requestProviderLeave(action:()=>void,origin?:HTMLElement){const operation=requests.active.value;if(operation&&(operation.domain!=='availability'||operation.phase==='unconfirmed')){blockedLeave();return;}leaveScope.value='provider';if(source.busy.value||source.uncertain.value||providerSave.busy.value||providerSave.uncertain.value||providerRemove.busy.value||providerRemove.uncertain.value)return;if(provider.dirty.value){pendingLeave=action;decisionReturn.value=origin??(document.activeElement instanceof HTMLElement?document.activeElement:null);providerLeaveOpen.value=true;}else action();}
function keepProvider(){providerLeaveOpen.value=false;pendingLeave=null;}
async function discardProvider(){
 const action=pendingLeave,scope=leaveScope.value;
 pendingLeave=null;
 providerLeaveOpen.value=false;
 if(provider.value.value)await nextTick();
 provider.clear();
 if(scope==='workspace'){source.reset();embedding.clear();availability.clear();conflict.value=false;}
 action?.();
}
function openProvider(id:string,button:HTMLButtonElement){if(probes.busy.value||providerSave.busy.value||providerSave.uncertain.value||providerRemove.busy.value||providerRemove.uncertain.value)return;if(provider.value.value?.provider===id)return;if(requests.blocked.value&&!requests.pending.value&&!localOperationVisible.value&&!provider.dirty.value){provider.open(id);providerReturn.value=button;return;}requestProviderLeave(()=>{provider.open(id);providerReturn.value=button;});}
function closeProvider(origin?:HTMLElement){
 if(pageRecovery.value&&!provider.dirty.value){
  provider.clear();
  return;
 }
 requestProviderLeave(provider.clear,origin);
}
function chooseSource(mode:ModelSourceMode){
 if(mode!==source.mode.value)requestProviderLeave(()=>{provider.clear();source.select(mode);});
 return source.mode.value===mode;
}
function cancelSource(afterClear?: ()=>void){if(source.busy.value||source.uncertain.value)return;const cancel=()=>{source.reset();afterClear?.();if(decisionReturn.value?.closest('section[aria-label="Model source settings"], [aria-label="Model Access changes"]'))decisionReturn.value=sourceSection.value?.formElement??null;};if(source.dirty.value)requestProviderLeave(()=>{provider.clear();cancel();});else cancel();}
const canClearProvider=computed(()=>canEditProvider()&&!probes.busy.value);
function clearProviderDraft(){
 if(!canClearProvider.value||!provider.dirty.value)return;
 provider.refreshSaved(false);
 providerSave.clear();
 if(!anyDirty.value)conflict.value=false;
}
function clearSettings(){
 if(settingsLocked.value||!settingsDirty.value)return;
 settingsFocus=source.dirty.value?'source':'embedding';
 const clear=()=>{embedding.clear();partialSave.value=null;if(!anyDirty.value)conflict.value=false;};
 if(source.dirty.value)cancelSource(clear);else clear();
}

async function saveSettings(){
 if(!canSaveSettings.value)return;
 const captured=contextKey();
 const active=document.activeElement;
 const sourceDirty=source.dirty.value,embeddingDirty=embedding.dirty.value;
 settingsFocus=sourceDirty?'source':'embedding';
 if(sourceDirty&&embeddingDirty)partialSave.value=null;
 const embeddingEnablesSource=sourceDirty&&embeddingDirty&&source.mode.value==='byo'&&source.readiness.value.length>0&&
  config.value&&catalog.value&&!tenantSourceReadiness({...config.value,enabled_embedding_models:[embedding.view.value.selected]},catalog.value,embeddingPolicy()).length;
 const edits: ('source'|'embedding')[]=embeddingEnablesSource?['embedding','source']:['source','embedding'];
 settingsSaving.value=true;
 try{
  for(const field of edits){
   const setting=field==='source'?source:embedding;
   if(!setting.dirty.value)continue;
   await setting.save();
   if(captured!==contextKey())return;
   if(setting.dirty.value||setting.uncertain.value){
    if(document.activeElement===active)settingsForm(field)?.focus();
    return;
   }
   if(sourceDirty&&embeddingDirty&&settingsDirty.value)partialSave.value=field;
  }
 }finally{settingsSaving.value=false;}
}
const providerView=provider.value;
const probesView=computed(()=>({...probes.view.value,testUnavailable:host.value?.capabilities.test===false||!props.repository.testCredentials,discoveryUnavailable:host.value?.capabilities.discovery===false||!props.repository.discoverModels,canTest:probes.view.value.canTest&&!providerSave.busy.value&&!providerSave.uncertain.value&&!providerRemove.busy.value&&!providerRemove.uncertain.value&&!availability.busy.value&&!availability.uncertain.value,canRefresh:probes.view.value.canRefresh&&!providerSave.busy.value&&!providerSave.uncertain.value&&!providerRemove.busy.value&&!providerRemove.uncertain.value&&!availability.busy.value&&!availability.uncertain.value}));
const testProvider=()=>{if(!providerSave.busy.value&&!providerSave.uncertain.value&&!providerRemove.busy.value&&!providerRemove.uncertain.value&&!availability.busy.value&&!availability.uncertain.value)return probes.test();};
const refreshProvider=()=>{if(!providerSave.busy.value&&!providerSave.uncertain.value&&!providerRemove.busy.value&&!providerRemove.uncertain.value&&!availability.busy.value&&!availability.uncertain.value)return probes.refresh();};
const providerSaveView=computed(()=>({...providerSave.view.value,unavailable:!capability('provider-save')}));
const providerRemoveView=computed(()=>({...providerRemove.view.value,unsupported:!capability('provider-remove')}));
const conflictMessage='Saved settings changed while you were editing. Review your unsaved choices before saving.';

defineExpose({
 requiresLeaveGuard:computed(()=>anyDirty.value||requests.blocked.value||settingsSaving.value),
 contextBlocked:computed(()=>requests.blocked.value||settingsSaving.value),
 settingsFooter,saveSettings,clearSettings,restoreSettingsFocus,requestWorkspaceLeave,
 leaveTitle:computed(()=>leaveScope.value==='workspace'?'Unsaved model access changes':'Unsaved provider changes'),
 leaveDescription:computed(()=>leaveScope.value==='workspace'?'Discard the unsaved model access choices before leaving?':'Discard the unsaved credentials and model choices before leaving this provider?'),
 providerLeaveOpen,decisionReturn,keepProvider,discardProvider,
});

const preview=computed(()=>config.value?{...config.value,mode:source.mode.value}:null);
let request:AbortController|null=null,hostRequest:AbortController|null=null,catalogRequest:AbortController|null=null,readSequence=0;
async function refreshEligibilityCatalog(){
 catalogRequest?.abort();const current=catalogRequest=new AbortController(),captured=contextKey(),version=requests.revision;
 catalogStale.value=true;catalogRefreshing.value=true;catalogRefreshError.value=null;
 try{const next=await retryRead(signal => props.repository.readModelOptions(signal),current.signal);if(current!==catalogRequest||current.signal.aborted||captured!==contextKey()||version!==requests.revision)return;catalog.value=next;catalogRevision.value++;catalogStale.value=false;}
 catch{if(current===catalogRequest&&!current.signal.aborted&&captured===contextKey())catalogRefreshError.value='Saved provider settings are confirmed. Couldn’t refresh model choices.';}
 finally{if(current===catalogRequest){catalogRequest=null;catalogRefreshing.value=false;}}
}
function clearEditors(){catalogRequest?.abort();catalogRequest=null;catalogStale.value=false;catalogRefreshing.value=false;catalogRefreshError.value=null;requests.retire();source.reset();probes.clear();providerSave.clear();providerRemove.clear();availability.clear();embedding.clear();provider.clear();providerLeaveOpen.value=false;pendingLeave=null;conflict.value=false;}
function applySnapshot(nextConfig:ModelAccessConfiguration,nextCatalog:ModelAccessCatalog,before:ModelAccessConfiguration|null,initial:boolean){
 const providerWasDirty=provider.dirty.value;
 if(!initial&&before){const providerId=provider.value.value?.provider;const providerChanged=providerWasDirty&&JSON.stringify(before.configurations.find(c=>c.provider===providerId))!==JSON.stringify(nextConfig.configurations.find(c=>c.provider===providerId));const providerCatalogChanged=providerWasDirty&&provider.value.value?.allowed.some(id=>!flattenModelCatalog(nextCatalog).some(model=>model.provider===providerId&&model.id===id));conflict.value=Boolean(providerChanged||providerCatalogChanged||source.dirty.value&&before.mode!==nextConfig.mode||embedding.dirty.value&&JSON.stringify(before.enabled_embedding_models)!==JSON.stringify(nextConfig.enabled_embedding_models)||availability.dirty.value&&JSON.stringify([before.disabled_providers,before.enabled_models])!==JSON.stringify([nextConfig.disabled_providers,nextConfig.enabled_models]));}
 config.value=nextConfig;catalog.value=nextCatalog;catalogRevision.value++;catalogRequest?.abort();catalogRequest=null;catalogStale.value=false;catalogRefreshing.value=false;catalogRefreshError.value=null;state.value='ready';refreshError.value=null;
 const opened=provider.value.value;
 if(!opened)return;
 if(providerOptions(nextConfig).some(option=>option.provider===opened.provider)){
  provider.refreshSaved(providerWasDirty);
  return;
 }
 provider.clear();providerSave.clear();providerRemove.clear();
 providerLeaveOpen.value=false;pendingLeave=null;
 navigationNotice.value=providerWasDirty?'This provider is no longer available. Its unsaved changes were discarded.':'This provider is no longer available.';
 void settleToolsFocus(document.getElementById('model-provider-heading'),true,()=>!provider.value.value);
}
function handleReadError(cause:unknown,initial:boolean){
 if(cause instanceof ModelAccessReadError&&cause.reason==='denied'){clearEditors();config.value=null;catalog.value=null;state.value='error';refreshError.value='You don’t have permission to read model access.';}
 else if(initial)state.value='error';
 else refreshError.value='Couldn’t refresh model access. Your unsaved choices are still available.';
}
async function readSettings(currentHost:ModelAccessHost,sequence:number,initial:boolean){request?.abort();const current=request=new AbortController(),captured=contextKey(),version=requests.revision;const before=config.value;
 try{const [nextConfig,nextCatalog]=await Promise.all([retryRead(signal => props.repository.readConfigurations(signal),current.signal),retryRead(signal => props.repository.readModelOptions(signal),current.signal)]);if(sequence!==readSequence||current!==request||current.signal.aborted||captured!==contextKey()||version!==requests.revision)return;
  applySnapshot(nextConfig,nextCatalog,before,initial);
 }catch(cause){if(sequence!==readSequence||current!==request||current.signal.aborted||captured!==contextKey())return;handleReadError(cause,initial);}
}
async function refresh(allowBundled=false){const sequence=++readSequence;hostRequest?.abort();const current=hostRequest=new AbortController();refreshError.value=null;probes.clear();const before=config.value,version=requests.revision;try{
 const useBundled=Boolean(allowBundled&&props.repository.hostAndSnapshot&&!requests.blocked.value&&!anyDirty.value);
 let nextHost:ModelAccessHost,bundledConfig:ModelAccessConfiguration|undefined,bundledCatalog:ModelAccessCatalog|undefined,bundledError:unknown;
 if(useBundled){
  const bundled=await retryRead(signal => props.repository.hostAndSnapshot!(signal),current.signal);
  nextHost=bundled.host;bundledConfig=bundled.config;bundledCatalog=bundled.catalog;bundledError=bundled.readError;
 }else{
  nextHost=await retryRead(signal => props.repository.host(signal),current.signal);
 }
 if(sequence!==readSequence||current!==hostRequest||current.signal.aborted)return;const previous=host.value,changed=!previous||previous.tenantId!==nextHost.tenantId||previous.clientEpoch!==nextHost.clientEpoch,revoked=previous?.canManageTenant===true&&nextHost.canManageTenant!==true,authorityChanged=Boolean(previous&&authority(previous)!==authority(nextHost));
 if(changed||revoked)clearEditors();else if(authorityChanged)requests.retire();if(authorityChanged)authorityEpoch.value++;host.value=nextHost;if(changed){request?.abort();config.value=null;catalog.value=null;state.value='loading';}
 if(nextHost.state!=='ready'){clearEditors();config.value=null;catalog.value=null;state.value='gated';return;}
 if(!changed&&requests.blocked.value){if(nextHost.canManageTenant===true)refreshError.value='A model access change is pending. Wait for its saved-state check before refreshing settings.';return;}
 if(useBundled){
  const initial=changed||!before;
  if(bundledError){handleReadError(bundledError,initial);return;}
  if(bundledConfig&&bundledCatalog){
   if(!changed&&version!==requests.revision)return;
   applySnapshot(bundledConfig,bundledCatalog,changed?null:before,initial);
   return;
  }
 }
 if(!config.value)state.value='loading';await readSettings(nextHost,sequence,changed||!config.value);
 }catch{if(current===hostRequest&&!current.signal.aborted){refreshError.value='Couldn’t verify model access workspace. Your previous changes remain protected.';if(!host.value)state.value='error';}}}
function regainFocus(){if(document.visibilityState==='visible')void refresh(false);}
let unsubscribeHost:(()=>void)|undefined;
function acceptHostFact(nextHost:ModelAccessHost){
 const previous=host.value;if(!previous)return;
 const changed=previous.tenantId!==nextHost.tenantId||previous.clientEpoch!==nextHost.clientEpoch,authorityChanged=authority(previous)!==authority(nextHost);
 if(!changed&&!authorityChanged)return;
 readSequence++;request?.abort();hostRequest?.abort();clearEditors();authorityEpoch.value++;host.value=nextHost;config.value=null;catalog.value=null;
 if(nextHost.canManageTenant!==true){state.value='error';refreshError.value='You don’t have permission to read model access.';}
 else{state.value='loading';refreshError.value=null;void nextTick(()=>refresh(true));}
}
watch(()=>props.repository,repository=>{unsubscribeHost?.();clearEditors();const cachedH=repository.cachedHost?.()??null,cachedS=cachedH?.canManageTenant===true?repository.cachedSnapshot?.()??null:null;if(cachedH&&cachedS){host.value=cachedH;config.value=cachedS.config;catalog.value=cachedS.catalog;catalogRevision.value++;state.value='ready';refreshError.value=null;}else{host.value=null;config.value=null;catalog.value=null;state.value='loading';}unsubscribeHost=repository.subscribeHost?.(acceptHostFact);void refresh(true);},{immediate:true});
onMounted(()=>window.addEventListener('focus',regainFocus));
onBeforeUnmount(()=>{unsubscribeHost?.();window.removeEventListener('focus',regainFocus);request?.abort();hostRequest?.abort();catalogRequest?.abort();readSequence++;source.dispose();probes.dispose();providerSave.dispose();providerRemove.dispose();availability.dispose();embedding.dispose();provider.clear();pendingLeave=null;requests.dispose();});
holdStartupWhile(() => state.value === "loading");
const settingsFailure=ref<InstanceType<typeof ReadFailureAlert>|null>(null);
const providerDetail=ref<InstanceType<typeof ModelAccessProviderDetail>|null>(null);
async function retrySettings(button: HTMLButtonElement) {
 const restoreFocus = document.activeElement === button;
 await refresh();
 await nextTick();
 if (!restoreFocus || document.activeElement !== document.body) return;
 if (state.value !== 'ready' || refreshError.value) settingsFailure.value?.focus({ preventScroll: true });
 else if (providerDetail.value) providerDetail.value.focusHeading();
 else sourceSection.value?.formElement?.focus({ preventScroll: true });
}
</script>
<template>
 <SettingsPage title="Model Access">
  <template #feedback>
  <AcornStack v-if="state!=='ready'||refreshError||navigationNotice||catalogRefreshing||catalogRefreshError||conflict||pageRecovery">
  <AcornText v-if="navigationNotice" size="sm" role="status"><p>{{navigationNotice}}</p></AcornText>
  <ReadFailureAlert v-if="!providerView&&(refreshError||state==='error')" ref="settingsFailure" :message="refreshError||'Couldn’t load model access.'" action-label="Retry model access" :hide-action="state!=='error'&&(state!=='ready'||requests.blocked.value)" @retry="retrySettings"/>
  <LoadingStatus v-if="!providerView&&catalogRefreshing" message="Refreshing model choices…" />
  <ReadFailureAlert v-if="!providerView&&catalogRefreshError" :message="catalogRefreshError" action-label="Retry model choices" @retry="refreshEligibilityCatalog"/>
  <AcornInlineAlert v-if="!providerView&&conflict" tone="warning" announcement="assertive"><div data-acorn-inline-alert-message><AcornText size="sm"><p>{{conflictMessage}}</p></AcornText></div></AcornInlineAlert>
  <ModelAccessOperationStatus v-if="pageRecovery" :operation="pageRecovery" :checking="requests.checking.value" @reconcile="requests.reconcile" @review="requests.review"/>
  <LoadingStatus view v-if="state==='loading'" :message="host?.state==='ready' ? 'Loading model access…' : 'Checking Model Access workspace…'" />
  <LoadingStatus view v-else-if="state==='gated'&&host?.state==='checking-tenant'" message="Checking model access workspace…" />
  <AcornText v-else-if="state==='gated'" size="sm" role="status"><p>{{host?.state==='target-selection'?'Choose a workspace before loading model settings.':'Couldn’t verify model access workspace.'}}</p></AcornText>
  </AcornStack>
  </template>
    <AcornStack v-if="state==='ready'&&catalog&&preview" :key="contextKey()" class="model-access-sections" role="region" aria-label="Model Access settings">
     <ModelAccessSource ref="sourceSection" :mode="source.mode.value" :can-manage="host?.canManageTenant===true" :dirty="source.dirty.value" :saving="source.busy.value" :busy="settingsSaving||sourceBusy" :uncertain="source.uncertain.value" :readiness="source.readiness.value" :error="source.error.value" :status="source.status.value" :available="sourceAvailable" @clear="cancelSource" :request-mode="chooseSource" @reconcile="source.reconcile"/>
     <template v-if="host?.canManageTenant===true">
      <ModelAccessEmbedding ref="embeddingSection" :state="embeddingEditor" :repository="repository" :revision="catalog" @choose="embedding.choose" @reconcile="embedding.reconcile"/>
      <ModelAccessOverview :config="preview" :catalog="catalog" :selected-provider="provider.value.value?.provider??null" :provider-disabled="embedding.busy.value||embedding.uncertain.value||source.busy.value||source.uncertain.value||probes.busy.value||providerSave.busy.value||providerSave.uncertain.value||providerRemove.busy.value||providerRemove.uncertain.value" @open-provider="openProvider">
       <ModelAccessAvailabilityStatus v-if="source.mode.value==='platform'&&!provider.value.value&&(availability.dirty.value||availability.busy.value||availability.uncertain.value||availability.view.value.error)" :state="availability.view.value" @retry="availability.retry" @reconcile="availability.reconcile"/>
      </ModelAccessOverview>
     </template>
    </AcornStack>
 </SettingsPage>
 <slot v-if="!providerView" name="leave-dialog" />
 <ModelAccessProviderDetail v-if="providerView" :key="providerView.provider" ref="providerDetail"
   :draft="providerView" :return-focus="providerReturn" :tenant-id="showTenant?host?.tenantId:null"
   :dirty="provider.dirty.value" :can-clear="canClearProvider" :models="provider.models.value"
   :probe="probesView" :save="providerSaveView" :remove="providerRemoveView"
   :tenant-mode="source.mode.value==='byo'" :locked="requests.blocked.value||catalogStale"
   :availability="availability.view.value" :platform-models="availability.models.value"
   @close="closeProvider" @edit="provider.edit" @toggle="provider.toggle"
   @test="testProvider" @refresh="refreshProvider" @submit="providerSave.save" @clear="clearProviderDraft"
   @reconcile="providerSave.reconcile" @review="providerSave.review"
   @remove-request="providerRemove.open" @remove-confirm="providerRemove.confirm"
   @remove-cancel="providerRemove.cancel" @remove-reconcile="providerRemove.reconcile"
   @platform-provider="availability.provider(providerView.provider,$event)" @platform-model="availability.model"
   @remove-unavailable="availability.removeUnsupported" @retry-availability="availability.retry"
   @reconcile-availability="availability.reconcile">
  <template #feedback>
   <AcornInlineAlert v-if="pageRecovery" tone="info" announcement="polite">
    <div data-acorn-inline-alert-message><AcornText size="sm"><p>Close provider details to review the previous model access change.</p></AcornText></div>
   </AcornInlineAlert>
   <ReadFailureAlert v-if="refreshError" ref="settingsFailure" :message="refreshError" action-label="Retry model access" :hide-action="requests.blocked.value" @retry="retrySettings"/>
   <LoadingStatus v-if="catalogRefreshing" message="Refreshing model choices…" />
   <ReadFailureAlert v-if="catalogRefreshError" :message="catalogRefreshError" action-label="Retry model choices" @retry="refreshEligibilityCatalog"/>
   <AcornInlineAlert v-if="conflict" tone="warning" announcement="assertive"><div data-acorn-inline-alert-message><AcornText size="sm"><p>{{conflictMessage}}</p></AcornText></div></AcornInlineAlert>
  </template>
  <template #leave-dialog><slot name="leave-dialog" /></template>
 </ModelAccessProviderDetail>
</template>

<style scoped>
.model-access-sections { --acorn-stack-gap: var(--acorn-space-12); }
</style>
