<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import{computed,inject,nextTick,onBeforeUnmount,onMounted,ref,useId,watch}from'vue';
import{AcornForm,AcornPageContent,AcornSelect,AcornStack,AcornViewResult,type ViewResultValue}from'@esconsulting-io/acorn-ui-vue';
import type{SelectChangeRequestDetail,SelectElement}from'@esconsulting-io/acorn-ui-vue';
import{AcornText}from'../AcornTypography';
import ReadFailureAlert from '../ReadFailureAlert.vue';
import { holdStartupWhile } from '../../composables/startup-readiness';
import { retryRead } from '../../lib/read-recovery';
import { sessionSignInKey } from '../../lib/auth';
import UsageOverview from'./UsageOverview.vue';import UsageLatency from'./UsageLatency.vue';import UsageEntities from'./UsageEntities.vue';import UsagePeopleAgents from'./UsagePeopleAgents.vue';import UsageDiagnostics from'./UsageDiagnostics.vue';
import{usageRanges,usageTabs,type UsageHost,type UsageMetricComparison,type UsageMetrics,type UsageRange,type UsageRepository,type UsageTab}from'../../lib/usage';import type{UsageTool}from'../../lib/usage-tables';import{createUsageRead}from'../../lib/usage-read';
const props=defineProps<{repository:UsageRepository}>();
const rangeId=useId();
const signIn=inject(sessionSignInKey,null);
const root=ref<HTMLElement|null>(null),host=createUsageRead<UsageHost>(),metrics=createUsageRead<UsageMetrics>(),tools=createUsageRead<UsageTool[]>(),range=ref<UsageRange>('30d'),tab=ref<UsageTab>('overview');
const comparison=createUsageRead<{snapshot:UsageMetrics;value:UsageMetricComparison|null}>();
let attached=true,metricGeneration=0,hostRefresh:AbortController|null=null,revalidateQueued=false,lastRevalidateAt=0;
const ready=computed(()=>host.status.value==='ready'&&host.data.value?.enabled&&host.data.value.state==='ready'&&host.data.value.canManageTenant===true&&host.data.value.metricsAvailable!==false);
const checkingHost=computed(()=>host.status.value==='idle'||host.status.value==='loading');
const rangeDisabled=computed(()=>!ready.value||metrics.status.value==='loading'&&metrics.data.value===null);
function ownsFocus(){return Boolean(root.value?.contains(document.activeElement));}
async function restoreFocus(wasInside:boolean, retryFeedback?:HTMLElement){
 await nextTick();
 const focused=document.activeElement;
 if(attached&&wasInside&&(focused===document.body||focused===retryFeedback))root.value?.querySelector<HTMLElement>('#agents-page-heading')?.focus({preventScroll:true});
}
function clearProtected(){metricGeneration++;comparison.clear();metrics.clear();tools.clear();}
function ensureTools(){if(ready.value&&props.repository.tools&&(tools.status.value==='idle'||tools.status.value==='error'))void tools.load(signal=>props.repository.tools!(signal));}
function acceptHost(value:UsageHost){const inside=ownsFocus(),wasReady=ready.value,changed=host.data.value?.identityKey!==value.identityKey;if(changed){clearProtected();range.value='30d';tab.value='overview';}if(value.canManageTenant!==true||value.state!=='ready'||!value.enabled||value.metricsAvailable===false)clearProtected();host.accept(value);if(changed&&wasReady&&ready.value){void loadMetrics();ensureTools();}void restoreFocus(inside);}
function loadHost(force=false){
 const repository=props.repository;
 if(force||!repository.hostAndInitial)return host.load(signal=>repository.host(signal));
 const selectedRange=range.value,generation=++metricGeneration,inside=ownsFocus();
 return host.load(async signal=>{
  const bundled=await repository.hostAndInitial!(selectedRange,signal);
  if(!attached||signal.aborted||repository!==props.repository)return bundled.host;
  if(bundled.host.enabled&&bundled.host.state==='ready'&&bundled.host.canManageTenant===true&&bundled.host.metricsAvailable!==false){
   if(bundled.metrics!==undefined){
    metrics.accept(bundled.metrics);
   }else if(bundled.metricsError!==undefined){
    metrics.fail('Usage data could not load.');
   }
   if(bundled.tools!==undefined)tools.accept(bundled.tools);
   if(generation===metricGeneration)void restoreFocus(inside);
  }
  return bundled.host;
 });
}
async function loadMetrics(options:{background?:boolean; retryFeedback?:HTMLElement}={}){
 const repository=props.repository,generation=++metricGeneration,inside=ownsFocus(),retrying=metrics.status.value==='error';
 await metrics.load(signal=>repository.metrics(range.value,signal,{force:Boolean(options.background||retrying)}),{retainData:!retrying&&metrics.data.value!==null});
 if(attached&&repository===props.repository&&generation===metricGeneration)void restoreFocus(inside,metrics.status.value==='ready'?options.retryFeedback:undefined);
}
function retryMetrics(event:Event){
 const feedback=event.currentTarget;
 void loadMetrics({retryFeedback:feedback instanceof HTMLElement&&document.activeElement===feedback?feedback:undefined});
}
async function revalidate(){
 if(host.data.value?.state==='session-expired')return;
 const now=Date.now();
 if(hostRefresh){if(now-lastRevalidateAt>=50)revalidateQueued=true;return;}
 lastRevalidateAt=now;
 revalidateQueued=false;
 const controller=hostRefresh=new AbortController(),repository=props.repository;
 try{const next=await retryRead(signal => repository.host(signal), controller.signal);if(!attached||controller.signal.aborted||repository!==props.repository)return;acceptHost(next);if(ready.value&&(!repository.isFresh?.(range.value)||metrics.status.value==='error'))void loadMetrics({background:true});}
 catch{if(attached&&!controller.signal.aborted&&repository===props.repository){const inside=ownsFocus();clearProtected();host.fail('Could not verify Usage access.');void restoreFocus(inside);}}
 finally{
  if(hostRefresh===controller){
   hostRefresh=null;
   if(revalidateQueued&&attached&&repository===props.repository){revalidateQueued=false;void revalidate();}
  }
 }
}
function onVisible(){if(document.visibilityState==='visible')void revalidate();}
watch(()=>props.repository,(repository,_previous,onCleanup)=>{
 hostRefresh?.abort();hostRefresh=null;clearProtected();range.value='30d';tab.value='overview';
 const stop=repository.subscribeHost?.(next=>{if(attached&&repository===props.repository)acceptHost(next);});
 onCleanup(()=>stop?.());
 const cachedH=repository.cachedHost?.()??null;
 const cachedS=cachedH?.enabled&&cachedH.state==='ready'&&cachedH.canManageTenant===true&&cachedH.metricsAvailable!==false?repository.cachedSnapshot?.('30d')??null:null;
 if(cachedH&&cachedS){
  host.accept(cachedH);
  metrics.accept(cachedS.metrics);
  if(cachedS.tools)tools.accept(cachedS.tools);
  void revalidate();
 }else{
  void loadHost();
 }
},{immediate:true});
watch(ready,()=>{if(ready.value){if(metrics.status.value==='idle')void loadMetrics();ensureTools();}else{const inside=ownsFocus();clearProtected();void restoreFocus(inside);}},{immediate:true});
watch([ready,metrics.status,metrics.data,range,()=>props.repository],([allowed,status,snapshot,selectedRange,repository])=>{
 comparison.clear();
 if(!allowed||status!=='ready'||!snapshot||snapshot.range!==selectedRange||selectedRange==='all'||!repository.comparison)return;
 void comparison.load(async signal=>{
  await nextTick();
  signal.throwIfAborted();
  return {snapshot,value:await repository.comparison!(snapshot,signal)};
 });
},{immediate:true});
const displayedComparison=computed(()=>{
 const snapshot=metrics.data.value,loaded=comparison.data.value;
 return loaded&&loaded.snapshot===snapshot?loaded.value:snapshot?.comparison;
});
watch(tab,()=>{ensureTools();});
watch(range,()=>{if(ready.value)void loadMetrics();});
function changeRange(event:CustomEvent<SelectChangeRequestDetail>){const value=event.detail.value;if(usageRanges.some(item=>item.value===value)&&ready.value&&!rangeDisabled.value){(event.currentTarget as SelectElement).value=value;range.value=value as UsageRange;}}
const hostFailure=computed<ViewResultValue>(()=>({state:'error',heading:'Couldn’t verify workspace access for Usage.',action:{label:'Retry Usage workspace'}}));
const refreshingMetrics = computed(() => metrics.status.value === 'loading' && metrics.data.value !== null);
const rangeLoadingMessage = computed(() => {
 const previous = metrics.data.value?.range;
 if (!refreshingMetrics.value || !previous || previous === range.value) return null;
 if (previous === 'all') return 'Showing all-time results while usage data updates…';
 const previousLabel = usageRanges.find(item => item.value === previous)?.label.toLowerCase();
 return previousLabel ? `Showing the ${previousLabel} while usage data updates…` : null;
});
const metricsResult=computed<ViewResultValue>(()=>{
 if(metrics.status.value==='error')return{state:'error',heading:metrics.error.value??'Usage data could not load.',action:{label:'Retry usage data'}};
 if(!metrics.data.value)return{state:'loading',heading:'Loading usage data…'};
 return{state:'ready'};
});
function changeTab(value:string|null){if(usageTabs.some(item=>item.id===value))tab.value=value as UsageTab;}
onMounted(()=>{window.addEventListener('focus',revalidate);document.addEventListener('visibilitychange',onVisible);});
onBeforeUnmount(()=>{attached=false;hostRefresh?.abort();host.abort();clearProtected();window.removeEventListener('focus',revalidate);document.removeEventListener('visibilitychange',onVisible);});
holdStartupWhile(() => host.status.value === "idle" || host.status.value === "loading" || metrics.status.value === "loading" || (tab.value === "usage-entities" && tools.status.value === "loading"));
</script>
<template><div ref="root" class="usage-workspace"><AcornPageContent :value="{ title: 'Usage', headingId: 'agents-page-heading' }" :tabs="usageTabs" :active-tab="tab" tabs-label="Usage sections" @tabs-change-request="changeTab($event.detail.value)">
 <template v-if="ready||checkingHost" #tab-controls>
  <AcornForm layout="horizontal"><form @submit.prevent><label :for="rangeId" class="sr-only">Usage range</label><AcornSelect :value="range" controlled @select-change-request="changeRange"><select :id="rangeId" data-acorn-select-control :disabled="rangeDisabled"><option v-for="item in usageRanges" :key="item.value" :value="item.value">{{item.label}}</option></select></AcornSelect></form></AcornForm>
 </template>
 <template #default="{ tab: panel }"><AcornStack v-if="panel===tab" data-composition-type="report">
 <ReadFailureAlert v-if="host.data.value?.state==='session-expired'" message="Your session expired. Sign in again to view Usage." action-label="Sign in" :hide-action="!signIn" :disabled="signIn?.pending.value" @retry="signIn?.start()" />
 <LoadingStatus view v-else-if="checkingHost" message="Checking Usage workspace…" />
 <AcornViewResult v-else-if="host.status.value==='error'||host.data.value?.state==='verification-error'" :value="hostFailure" @view-result-action-request="loadHost(true)" />
 <AcornText v-else-if="host.data.value?.canManageTenant!==true" size="sm"><p>Only administrators can view usage here.</p></AcornText>
 <AcornText v-else-if="!host.data.value?.enabled" size="sm"><p>Usage is unavailable in this workspace.</p></AcornText>
 <AcornText v-else-if="host.data.value?.metricsAvailable===false" size="sm"><p>Usage metrics are unavailable in this workspace.</p></AcornText>
 <AcornText v-else-if="host.data.value?.state==='target-selection'" size="sm"><p>Choose a workspace before loading Usage.</p></AcornText>
 <LoadingStatus view v-else-if="!ready" :message="host.data.value?.state==='provisioning'?'Preparing Usage workspace…':'Checking Usage workspace…'" />
 <template v-else-if="host.data.value">
   <LoadingStatus v-if="rangeLoadingMessage" :message="rangeLoadingMessage" />
   <AcornViewResult :value="metricsResult" :aria-busy="refreshingMetrics || undefined" @view-result-action-request="retryMetrics">
    <template v-if="metrics.data.value&&metrics.status.value!=='error'">
     <UsageEntities v-if="panel==='usage-entities'" :metrics="metrics.data.value" :presentation="host.data.value.presentation" :tools="tools.data.value??[]" :loading="false"/>
     <UsagePeopleAgents v-else-if="panel==='people-agents'" :metrics="metrics.data.value" :presentation="host.data.value.presentation" :loading="false"/>
     <UsageOverview v-else-if="panel==='overview'" :metrics="metrics.data.value" :comparison="displayedComparison" :presentation="host.data.value.presentation"/>
     <UsageLatency v-else-if="panel==='latency'" :metrics="metrics.data.value" :comparison="displayedComparison" :presentation="host.data.value.presentation"/>
     <UsageDiagnostics v-else-if="panel==='diagnostics'" :metrics="metrics.data.value" :comparison="displayedComparison" :presentation="host.data.value.presentation"/>
    </template>
   </AcornViewResult>
   <slot v-if="panel==='overview'" name="child-report" :range="range" :since="metrics.data.value?.range === range ? metrics.data.value.since : null"
     :period-unavailable="metrics.status.value === 'error'" />
 </template>
</AcornStack></template>
 </AcornPageContent></div></template>
<style scoped>
.usage-workspace { min-inline-size:0; }
</style>
