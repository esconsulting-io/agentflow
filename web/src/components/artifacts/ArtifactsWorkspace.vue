<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import { useArtifactDetailsEdit } from '../../composables/useArtifactDetailsEdit';
import { holdStartupWhile } from "../../composables/startup-readiness";
import {computed,nextTick,onBeforeUnmount,reactive,ref,shallowRef,watch} from 'vue';
import {AcornButton} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import ArtifactTypesCollection from './ArtifactTypesCollection.vue';
import ArtifactLeaveDialog from './ArtifactLeaveDialog.vue';
import {ArtifactWriteError,artifactLabel,artifactsContextKey} from '../../lib/artifacts';
import {contextLabel} from '../../lib/workspace-scope';
import type {ArtifactsHost,ArtifactTypeRecord,ArtifactsCompanionView,ArtifactAvailabilityConfirmation,ArtifactIntakeState} from '../../lib/artifacts';
import type {ArtifactsRepository} from '../../lib/artifacts-repository';
import type {WorkspaceContext} from '../../lib/workspace-scope';
import type {ArtifactAuthoringBridge,ArtifactAuthoringHost} from '../../lib/artifact-authoring';
import {createArtifactAuthoringIntent} from '../../lib/artifact-authoring-host';
const props=defineProps<{repository:ArtifactsRepository;context:WorkspaceContext;authoringBridge?:ArtifactAuthoringBridge;authoringHost?:ArtifactAuthoringHost}>();
const host=shallowRef<ArtifactsHost|null>(null),types=shallowRef<ArtifactTypeRecord[]>([]),state=ref<'loading'|'ready'|'error'>('loading');
const contextKey=computed(()=>artifactsContextKey(props.context));
const targetResolved=computed(()=>props.context.path===null||props.context.path.resolved);
const collection=ref<InstanceType<typeof ArtifactTypesCollection>|null>(null);
const intake=reactive<ArtifactIntakeState>({label:'',description:'',error:'',busy:false,change(field,value){if(!intake.busy){intake[field]=value;intake.error='';}},submit(){void launchAuthoring();}});
let launchId:string|null=null,launchRequest:AbortController|null=null;
async function launchAuthoring(){
 if(intake.busy)return;
 intake.error=!intake.label.trim()?'Give this artifact a name.':!intake.description.trim()?'Describe what the artifact should help the agent create.':'';
 if(intake.error)return;
 if(!props.authoringBridge||!props.authoringHost||!host.value){intake.error='Artifact design chat is not available in this prototype yet.';return;}
 const snapshot=companion.value,key=contextKey.value,repository=props.repository,current=launchRequest=new AbortController();intake.busy=true;
 try{const verified=await repository.host(key,current.signal);if(current!==launchRequest||repository!==props.repository||key!==contextKey.value||companion.value!==snapshot)return;host.value=verified;if(!verified.mainAgentId)throw Error('The authoring main agent is unavailable.');const intent=createArtifactAuthoringIntent(props.context,verified,{label:intake.label,description:intake.description},location.pathname+location.search);launchId=intent.id;await props.authoringBridge.launch(intent,props.authoringHost);if(companion.value===snapshot)acceptAuthoringLaunch(intent.id);}
 catch{if(companion.value===snapshot)intake.error='Could not open the artifact design chat. Try again.';}
 finally{if(current===launchRequest){intake.busy=false;launchId=null;launchRequest=null;}}
}
function acceptAuthoringLaunch(id:string){if(id!==launchId)return false;companion.value=null;Object.assign(intake,{label:'',description:'',error:''});return true;}
const leaveOpen=ref(false),leaveReturn=shallowRef<HTMLElement|null>(null),leaveNotice=ref('');
let pendingLeave:(()=>void)|null=null;
const companion=shallowRef<ArtifactsCompanionView|null>(null),panelOpen=computed(()=>companion.value!==null),panelLabel=computed(()=>companion.value?.title??'Artifact type');
let detailRequest:AbortController|null=null,selectedId:string|null=null,returnTarget:HTMLButtonElement|null=null;
const { allowed: canEditDetails, dirty: detailsDirty, locked: detailsLocked, view: detailsEdit, start: editDetails, clear: clearDetails } = useArtifactDetailsEdit({
 repository: () => props.repository,
 contextKey: () => contextKey.value,
 type: () => companion.value?.type ?? null,
 canManage: () => props.context.path === null && host.value?.canManage === true && !confirmation.value && !availabilityBusy.value && !uncertain.value,
 accept: acceptType,
});

function selectType(type: ArtifactTypeRecord, source: HTMLButtonElement) {
 requestWorkspaceLeave(() => {
  returnTarget = source;
  selectedId = type.id;
  void retrieveDetail(type.id, artifactLabel(type));
 }, source);
}
async function retrieveDetail(id:string,title:string){detailRequest?.abort();const current=detailRequest=new AbortController(),key=contextKey.value;companion.value={type:null,title,state:'loading'};try{const type=await props.repository.retrieveType(key,id,current.signal);if(current!==detailRequest||current.signal.aborted||key!==contextKey.value)return;companion.value={type,title:artifactLabel(type),state:'ready'};}catch{if(current===detailRequest&&!current.signal.aborted&&key===contextKey.value)companion.value={type:null,title,state:'error'};}}
function closePanel(restoreFromDrawer=false){
 const source = document.activeElement;
 requestWorkspaceLeave(() => closeVerifiedPanel(restoreFromDrawer), source instanceof HTMLElement ? source : undefined);
}
function closeIntake(){closePanel(true);}
function closeVerifiedPanel(restoreFromDrawer=false){if(intake.busy)return;const active=document.activeElement,recover=restoreFromDrawer||active===document.body||active instanceof HTMLElement&&Boolean(active.closest('acorn-panel'));detailRequest?.abort();detailRequest=null;companion.value=null;selectedId=null;const target=returnTarget;void nextTick(()=>{if(!recover)return;if(target?.isConnected&&target.getClientRects().length)target.focus({preventScroll:true});else collection.value?.focusCollection();});}
function retryDetail(){if(selectedId)void retrieveDetail(selectedId,companion.value?.title??'Artifact type');}
function createType(){if(host.value?.canManage!==true||!host.value.canCreate||panelOpen.value)return;returnTarget=document.activeElement instanceof HTMLButtonElement?document.activeElement:null;selectedId=null;Object.assign(intake,{label:'',description:'',error:''});companion.value={mode:'create',intake,type:null,title:'New artifact',state:'ready'};}
const intakeDirty=computed(()=>companion.value?.mode==='create'&&Boolean(intake.label||intake.description));
const requiresLeaveGuard=computed(()=>intakeDirty.value||detailsDirty.value||detailsLocked.value||availabilityBusy.value||Boolean(uncertain.value));
function requestWorkspaceLeave(action:()=>void,origin?:HTMLElement){if(intake.busy){leaveNotice.value='Finish opening the artifact design chat before leaving.';return;}if(availabilityBusy.value){leaveNotice.value='Finish verifying the pending artifact availability change before leaving.';return;}if(detailsLocked.value){leaveNotice.value='Verify the saved artifact details before leaving.';return;}if(intakeDirty.value||detailsDirty.value){pendingLeave=action;leaveReturn.value=origin??(document.activeElement instanceof HTMLElement?document.activeElement:null);leaveOpen.value=true;return;}action();}
watch(detailsLocked, locked => { if (!locked) leaveNotice.value = ''; });
function keepIntake(){leaveOpen.value=false;pendingLeave=null;}
async function discardIntake(){
 const action=pendingLeave,draft=companion.value;
 pendingLeave=null;leaveOpen.value=false;
 await nextTick();
 if(companion.value!==draft)return;
 if(detailsEdit.value){clearDetails();action?.();return;}
 companion.value=null;
 Object.assign(intake,{label:'',description:'',error:''});
 action?.();
}
defineExpose({panelOpen,panelLabel,companion,closePanel,closeIntake,retryDetail,canEditDetails,detailsEdit,editDetails,requiresLeaveGuard,requestWorkspaceLeave,acceptAuthoringLaunch});
let request:AbortController|null=null;
const confirmation=shallowRef<ArtifactAvailabilityConfirmation|null>(null),availabilityBusy=ref(false),availabilityReturn=shallowRef<HTMLElement|null>(null),errorMessage=ref(''),uncertain=shallowRef<ArtifactAvailabilityConfirmation|null>(props.repository.recovery.current);
let availabilityRequest:AbortController|null=null;
async function requestAvailability(type:ArtifactTypeRecord,value:boolean|null,source:HTMLElement){if(confirmation.value||detailsEdit.value||availabilityBusy.value||uncertain.value||host.value?.canManage!==true||!host.value.canSetAvailability)return;const key=contextKey.value,current=availabilityRequest=new AbortController();availabilityBusy.value=true;try{const detail=await props.repository.retrieveType(key,type.id,current.signal);if(current!==availabilityRequest||key!==contextKey.value)return;
 if(!host.value?.canManage||!host.value.canSetAvailability||detail.available!==type.available||detail.availabilitySource?.local!==type.availabilitySource?.local)throw Error('Artifact availability changed.');
 const path=props.context.path,scope=path?.scope;const available=value??detail.availabilitySource?.parent?.enabled??detail.available;
 if(value===null&&!detail.availabilitySource?.local)throw Error('No availability override.');
 availabilityReturn.value=source;confirmation.value={label:artifactLabel(detail),targetLabel:path?contextLabel(props.context):'this tenant',current:detail,command:{reset:value===null,context:key,id:detail.id,available,mode:path?'scope':'tenant',binding:{resource_type:'artifact_type',resource_id:detail.id,binding_action:available?'add':'remove',binding_document:{enabled:available},provider_id:props.context.provider.provider_id,scope_type:scope?.scope_type??'tenant',scope_id:scope?.scope_id??null,path:path?.path??[]}}};availabilityBusy.value=false;await confirmAvailability();}catch{if(current===availabilityRequest&&key===contextKey.value){state.value='error';errorMessage.value='Couldn’t update artifact availability.';}}finally{if(current===availabilityRequest)availabilityBusy.value=false;}}
function acceptType(type:ArtifactTypeRecord){types.value=types.value.map(t=>t.id===type.id?type:t);if(companion.value?.type?.id===type.id)companion.value={...companion.value,type,title:artifactLabel(type)};}
async function confirmAvailability(){
 const change=confirmation.value;
 if(!change||availabilityBusy.value)return;
 const repository=props.repository,focusTarget=availabilityReturn.value;
 repository.recovery.current=change;
 availabilityBusy.value=true;
 const current=availabilityRequest=new AbortController();
 try{
  await repository.setAvailability(change.command,current.signal);
  const saved=await repository.retrieveType(change.command.context,change.command.id,current.signal);
  if(change.command.reset?saved.availabilitySource?.local!==false:saved.available!==change.command.available||saved.availabilitySource?.parent&&!saved.availabilitySource.local)throw new Error('Unconfirmed availability');
  repository.recovery.current=null;
  if(current!==availabilityRequest||repository!==props.repository)return;
  if(change.command.context===contextKey.value)acceptType(saved);
  uncertain.value=null;
  confirmation.value=null;
  void nextTick(()=>{
   if(change.command.context===contextKey.value&&focusTarget&&!focusTarget.isConnected&&document.activeElement===document.body){
    collection.value?.focusCollection();
   }
  });
 }catch(cause){
  const rejected=cause instanceof ArtifactWriteError&&cause.definite;
  repository.recovery.current=rejected?null:change;
  if(current!==availabilityRequest||repository!==props.repository)return;
  confirmation.value=null;
  if(rejected){
   uncertain.value=null;
   if(change.command.context===contextKey.value){state.value='error';errorMessage.value='Couldn’t update artifact availability.';}
  }else uncertain.value=change;
 }finally{if(current===availabilityRequest)availabilityBusy.value=false;}
}
async function reconcileAvailability(){const change=uncertain.value;if(!change||availabilityBusy.value)return;const repository=props.repository;availabilityBusy.value=true;const current=availabilityRequest=new AbortController();try{const saved=await(repository.recovery.verify?repository.recovery.verify(change,current.signal):repository.retrieveType(change.command.context,change.command.id,current.signal));if(current!==availabilityRequest||repository!==props.repository)return;if(change.command.context===contextKey.value)acceptType(saved);repository.recovery.current=null;uncertain.value=null;leaveNotice.value='';}catch{}finally{if(current===availabilityRequest)availabilityBusy.value=false;}}
async function loadTypes(){request?.abort();const current=request=new AbortController(),key=contextKey.value;state.value='loading';errorMessage.value='';try{const result=await props.repository.listTypes(key,current.signal);if(current!==request||current.signal.aborted||key!==contextKey.value)return;types.value=result;state.value='ready';}catch{if(current===request&&!current.signal.aborted)state.value='error';}}
async function load(silent=false, force=false){
 request?.abort();const current=request=new AbortController(),key=contextKey.value,repository=props.repository;
 if(!silent){host.value=null;types.value=[];state.value='loading';}
 errorMessage.value='';
 try{
  if(!force&&repository.hostAndTypes&&targetResolved.value){
   const result=await repository.hostAndTypes(key,current.signal);
   if(current!==request||current.signal.aborted||key!==contextKey.value)return;
   host.value=result.host;
   if(result.host.state==='ready'){
    if(result.types!==undefined){types.value=result.types;state.value='ready';}
    else if(result.listError){types.value=[];state.value='error';}
   }
   return;
  }
  const result=await repository.host(key,current.signal);
  if(current!==request||current.signal.aborted||key!==contextKey.value)return;
  host.value=result;
  if(result.state==='ready'&&targetResolved.value)await loadTypes();
 }catch{if(current===request&&!current.signal.aborted)host.value={state:'verification-error',canManage:null,canCreate:false,canSetAvailability:false,tenantId:'',mainAgentId:null};}
}
let unsubscribeHost:(()=>void)|undefined;
watch([()=>props.repository,contextKey],()=>{launchRequest?.abort();launchRequest=null;launchId=null;intake.busy=false;unsubscribeHost?.();unsubscribeHost=props.repository.subscribeHost?.(value=>{host.value=value;if(!availabilityBusy.value)uncertain.value=props.repository.recovery.current;});detailRequest?.abort();companion.value=null;confirmation.value=null;uncertain.value=props.repository.recovery.current;leaveNotice.value='';const cachedHost=props.repository.cachedHost?.(contextKey.value)??null,cachedTypes=cachedHost?props.repository.cachedTypes?.(contextKey.value)??null:null;if(cachedHost&&cachedTypes&&targetResolved.value){host.value=cachedHost;types.value=cachedTypes;state.value='ready';void load(true);}else void load(false);},{immediate:true});onBeforeUnmount(()=>{launchRequest?.abort();launchRequest=null;unsubscribeHost?.();request?.abort();request=null;detailRequest?.abort();detailRequest=null;});
holdStartupWhile(() => !host.value || (host.value.state === "ready" && targetResolved.value && state.value === "loading"));
</script>
<template>
 <AcornHeading v-if="!(host?.state==='ready'&&targetResolved)" size="xl"><h2>Artifacts</h2></AcornHeading>
 <ArtifactTypesCollection :target-label="context.path?contextLabel(context):'This tenant'" :scoped="!!context.path" v-if="host?.state==='ready'&&targetResolved" ref="collection" :types="types" :state="state" :can-create="host.canManage===true&&host.canCreate" :can-set-availability="host.canManage===true&&host.canSetAvailability" :availability-busy="Boolean(detailsEdit)||availabilityBusy||Boolean(uncertain)" :error-message="errorMessage" :panel-open="panelOpen" @retry="loadTypes" @select="selectType" @create="createType" @availability="requestAvailability" />
 <template v-else-if="host?.state==='verification-error'"><AcornText size="sm" role="alert"><p>Couldn’t verify artifact workspace.</p></AcornText><AcornButton variant="secondary"><button type="button" @click="load(false, true)">Retry workspace verification</button></AcornButton></template>
 <AcornText v-else-if="host?.state==='target-selection'||host?.state==='ready'&&!targetResolved" size="sm" role="status"><p>Choose a workspace before loading artifact types.</p></AcornText>
 <LoadingStatus view v-else :message="host?.state==='provisioning'?'Preparing workspace…':'Checking artifact workspace…'" />
 <template v-if="uncertain"><AcornText role="alert" size="sm"><p>Artifact availability may have changed for {{uncertain.label}} in {{uncertain.targetLabel}}. Verify the saved value before making another change.</p></AcornText><AcornButton variant="secondary"><button type="button" :disabled="availabilityBusy" @click="reconcileAvailability">Verify artifact availability</button></AcornButton></template>
 <AcornText v-if="leaveNotice" role="alert" size="sm"><p>{{leaveNotice}}</p></AcornText>
 <ArtifactLeaveDialog :open="leaveOpen" :return-target="leaveReturn" :editing-details="Boolean(detailsEdit)" @keep="keepIntake" @discard="discardIntake" />
</template>
