<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import { holdStartupWhile } from "../../composables/startup-readiness";
import {computed,onBeforeUnmount,onMounted,ref,watch} from 'vue';
import {AcornPageContent,AcornViewResult,type ViewResultValue} from '@esconsulting-io/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import {reportingDays} from '../../lib/cost';
import type {CostRepository,CostRange,CostHost,CostSummary,ScopedCachingResult,CostBudget,CostEnforcement,CostReporting,CostPolicy,CostBudgetConfirmation,CostCapUpdate,CostUserConfirmation,CostUserBudget} from '../../lib/cost';
import {createCostRead} from '../../lib/cost-requests';
import CostReportingPanel from './CostReporting.vue';
import CostPartition from './CostPartition.vue';
import {canEditCostPartition,costPartitionMatches,hasCostPartition,type CostPartitionConfirmation,type CostPartitionFields} from '../../lib/cost-partition';
import CostAccountDefault from './CostAccountDefault.vue';
import {canEditCostTemplate,costTemplateUpdate,hasCostAccountDefault,type CostTemplate} from '../../lib/cost-template';
import CostOverview from './CostOverview.vue';
import CostRangeControl from './CostRangeControl.vue';
import CostBreakdown from './CostBreakdown.vue';
import CostCaching from './CostCaching.vue';
import CostBudgetPanel from './CostBudget.vue';
import CostBudgetUsers from './CostBudgetUsers.vue';
import {canEditCostCap,costExactMoney,scopedCostOverride} from '../../lib/cost-budget';
import {CostMutationError} from '../../lib/cost-mutations';
import {clearSettledCostFeedback,costAuthorityKey,costOwnerOperations} from '../../lib/cost-operations';
import type {CostReadStatus} from '../../lib/cost-requests';
import {canEditCostUser} from '../../lib/cost-user-budget';
import {costUserRows} from '../../lib/cost-breakdown';
import { routedViews } from '../../lib/routed-views';
import './cost.css';
const props=defineProps<{repository:CostRepository;ownerKey:string;host:CostHost|null;hostStatus:CostReadStatus;hostError:string|null}>();
const emit=defineEmits<{'retry-host':[];'host-update':[host:CostHost,restoreFocus:boolean]}>();
const hasChildReportRows = ref(false);
const acceptedAuthority=props.host?costAuthorityKey(props.host):null;
const store=costOwnerOperations(props.ownerKey,props.repository.sessionKey);clearSettledCostFeedback(store);
let active=true;
const host={data:computed(()=>props.host),status:computed(()=>props.hostStatus),error:computed(()=>props.hostError)};
type CostTab = keyof typeof routedViews.cost.tabs;
function isCostTab(value: string | null): value is CostTab {
 return value !== null && Object.hasOwn(routedViews.cost.tabs, value);
}
function costTabFromLocation(): CostTab {
 const value = window.location.hash.slice(1);
 return isCostTab(value) ? value : 'overview';
}
const range=ref<CostRange>('30d'),tab=ref<CostTab>(costTabFromLocation()),hasSummary=ref(false),reportingSettled=ref(false);
const summary=createCostRead<CostSummary>(),budget=createCostRead<CostBudget>(),enforcement=createCostRead<CostEnforcement>(),reporting=createCostRead<CostReporting>(),monthlyReporting=createCostRead<CostReporting>(),policy=createCostRead<CostPolicy>(),template=createCostRead<CostTemplate>();
const scopedCaching = createCostRead<ScopedCachingResult>();
const userBudgets = createCostRead<CostSummary>();
let acceptedUserBudgetRevision = -1;
const reads={summary,budget,enforcement,reporting,monthlyReporting,policy,template,scopedCaching};
const {capMutation,capMessage,capIntent,partitionMutation,partitionMessage,partitionIntent,templateMutation,templateMessage,templateIntent,userOperations,userOperationFor:storedUserOperationFor}=store;
function userOperationFor(id:string){const operation=storedUserOperationFor(id);observeUser(id);return operation;}
const partitionUnresolved=computed(()=>['writing','confirming','unknown','conflict'].includes(partitionMutation.phase.value));
const showPartition=computed(()=>Boolean(host.data.value&&hasCostPartition(host.data.value)));
const canEditPartition=computed(()=>Boolean(ready.value&&host.data.value&&policy.status.value==='ready'&&budget.status.value==='ready'&&canEditCostPartition(host.data.value,policy.data.value,budget.data.value)&&!['writing','confirming','unknown','conflict'].includes(capMutation.phase.value)));
const showAccountDefault=computed(()=>Boolean(host.data.value&&hasCostAccountDefault(host.data.value)));
const canEditTemplate=computed(()=>Boolean(ready.value&&host.data.value&&template.status.value==='ready'&&canEditCostTemplate(host.data.value)));
function prepareUser(id:string){const operation=userOperationFor(id);operation.message.value=null;if(!['writing','confirming','unknown','conflict'].includes(operation.mutation.phase.value))operation.mutation.reset();}
const ready=computed(()=>host.status.value==='ready'&&host.data.value?.enabled&&host.data.value.state==='ready'&&host.data.value.canManageTenant===true);
const showUserBudgets = computed(() => {
 const currentHost = host.data.value;
 return Boolean(currentHost && !(currentHost.presentation === 'scoped' && currentHost.pooledBudgets));
});
const userBudgetRows = computed(() => {
 const currentHost = host.data.value;
 if (!currentHost) return [];
 const diagnostics = currentHost.presentation === 'package' ? enforcement.data.value : null;
 return costUserRows(userBudgets.data.value ?? { by_user: [] }, diagnostics, currentHost.presentation)
  .sort((a, b) => a.user.localeCompare(b.user));
});
const standaloneNested = computed(() => {
 const target = host.data.value?.target;
 return target?.provider === 'standalone' && target.subject_type !== 'tenant';
});
const cachingMode = computed(() => {
 if (!props.repository.scopedCaching) return standaloneNested.value ? 'tenant-required' : 'summary';
 const result = scopedCaching.data.value;
 if (result && 'status' in result) return result.status;
 if (scopedCaching.status.value === 'ready' && result === null) return 'not-recorded';
 return 'scoped';
});
const scopedCachingActive = computed(() => tab.value === 'caching' && cachingMode.value !== 'summary');
const displayedRange = computed(() => scopedCachingActive.value && range.value === 'mtd' ? '30d' : range.value);
const cachingUnavailable = computed(() => scopedCachingActive.value &&
 (cachingMode.value === 'tenant-required' || cachingMode.value === 'not-recorded'));
const cachingReport = computed(() => {
 if (cachingMode.value === 'summary') return summary.data.value;
 const report = scopedCaching.data.value;
 return report && 'caching' in report ? report : null;
});
const cachingStatus = computed(() => cachingMode.value === 'summary' ? summary.status.value : scopedCaching.status.value);
const scopedLoading=computed(()=>host.data.value?.presentation==='scoped'&&(summary.status.value==='loading'&&!summary.data.value||budget.status.value==='loading'||!reportingSettled.value&&reporting.status.value==='loading'));
const checkingHost=computed(()=>host.status.value==='idle'||host.status.value==='loading');
const rangeLoading = computed(() => scopedCachingActive.value ? scopedCaching.status.value === 'loading'
 : summary.status.value === 'loading' || tab.value !== 'caching' && reporting.status.value === 'loading');
const rangeDisabled=computed(()=>!ready.value||(scopedCachingActive.value
 ? scopedCaching.status.value==='loading'&&scopedCaching.data.value===null
 : tab.value!=='caching'&&!reportingSettled.value&&scopedLoading.value||summary.status.value==='loading'&&!hasSummary.value));
watch(scopedCaching.data, result => {
 if (result && 'status' in result && result.status === 'summary' && summary.status.value !== 'loading' &&
     (summary.status.value !== 'ready' || summary.data.value?.range !== range.value)) void loadSummary();
});
function loadCaching() {
 if (cachingMode.value === 'summary') return loadSummary();
 const repository = props.repository;
 if (ready.value && repository.scopedCaching) {
  return scopedCaching.load(signal => repository.scopedCaching!(displayedRange.value, signal), { retainData: true });
 }
}
const canEditCap=computed(()=>Boolean(ready.value&&!partitionUnresolved.value&&host.data.value&&budget.status.value==='ready'&&(!scopedCostOverride(host.data.value)||policy.status.value==='ready')&&canEditCostCap(host.data.value,budget.data.value,policy.data.value)));
async function guardWrite(repository:CostRepository,signal:AbortSignal,allowed:(fresh:CostHost)=>boolean){
 const startingFocus=document.activeElement,taskSelector='.cost-workspace,.cost-user-dialog,.cost-user-budget-dialog';
 const startedInTask=startingFocus instanceof Element&&Boolean(startingFocus.closest(taskSelector));
 const restoreFocus=()=>startedInTask&&(document.activeElement===document.body||document.activeElement===startingFocus||Boolean(document.activeElement?.closest(taskSelector)));
 let fresh:CostHost;try{fresh=await repository.host(signal);}catch{if(active&&props.host)emit('host-update',{...props.host,state:'verification-error'},restoreFocus());throw new CostMutationError('rejected','Current Cost permission could not be verified. Reload before saving.');}
 signal.throwIfAborted();
 if(costAuthorityKey(fresh)!==acceptedAuthority){if(active)emit('host-update',{...fresh,state:'verification-error'},restoreFocus());throw new CostMutationError('rejected','Cost workspace changed. Reload before saving.');}
 if(active)emit('host-update',fresh,restoreFocus());
 if(!allowed(fresh))throw new CostMutationError('rejected','These Cost settings are read-only. Reload after access changes.');
 return fresh;
}
function supports(name:string){return host.data.value?.capabilities.includes(name)===true;}
async function loadSummary(){if(!active)return;if(supports('summary')){const revision=store.revision.value;await summary.load(signal=>props.repository.summary(range.value,signal),{retainData:true});if(!active)return;if(summary.status.value==='ready'){if(revision!==store.revision.value){if(store.acceptedSummaryRevision.value<store.revision.value)void loadSummary();return;}hasSummary.value=true;store.acceptedSummaryRevision.value=revision;}}else summary.unavailable();}
function readUserBudgetRoster(repository: CostRepository, signal: AbortSignal) {
 return repository.summary('all', signal);
}
async function loadUserBudgets(reuseReport = false) {
 if (!active || !ready.value || !showUserBudgets.value) return;
 if (!supports('summary')) {
  userBudgets.unavailable();
  return;
 }
 const repository = props.repository, revision = store.revision.value;
 const report = summary.data.value;
 if (reuseReport && summary.status.value === 'ready' && report?.range === 'all' &&
     store.acceptedSummaryRevision.value === revision) {
  userBudgets.accept(report);
  acceptedUserBudgetRevision = revision;
  return;
 }
 await userBudgets.load(signal => readUserBudgetRoster(repository, signal), { retainData: true });
 if (!active || repository !== props.repository || userBudgets.status.value !== 'ready') return;
 if (revision === store.revision.value) acceptedUserBudgetRevision = revision;
 else if (acceptedUserBudgetRevision < store.revision.value) void loadUserBudgets();
}
async function loadReporting() {
 if (host.data.value?.presentation !== 'scoped' || !supports('reporting')) {
  reporting.unavailable();
  return;
 }
 const window = range.value === 'mtd' ? 'mtd' : reportingDays(range.value);
 await reporting.load(signal => props.repository.reporting(window, signal), { retainData: true });
 if (['ready', 'error'].includes(reporting.status.value)) reportingSettled.value = true;
}
async function loadMonthlyReporting() {
 if(host.data.value?.presentation!=='scoped'||!host.data.value.pooledBudgets||!supports('reporting')){monthlyReporting.unavailable();return;}
 await monthlyReporting.load(signal=>props.repository.reporting('mtd',signal),{retainData:true});
}
async function loadEnforcement(){if(supports('enforcement'))await enforcement.load(signal=>props.repository.enforcement(signal));else enforcement.unavailable();}
async function loadBudget(){if(supports('budget'))await budget.load(signal=>props.repository.budget(signal));else budget.unavailable();}
async function loadPolicy(){if(host.data.value?.presentation==='scoped'&&supports('policy'))await policy.load(signal=>props.repository.policy(signal));else policy.unavailable();}
async function loadTemplate(){if(host.data.value&&hasCostAccountDefault(host.data.value)&&supports('template'))await template.load(signal=>props.repository.template(signal));else template.unavailable();}
function adoptTemplate(saved:CostTemplate,reconciled=false){template.accept(saved);templateMessage.value=reconciled?'Saved account default reloaded. Review your draft before saving.':templateMutation.acknowledged.value||Number(saved.document.monthly_cap_usd)===Number(templateIntent.value)?'Account default saved. Confirmed from saved template.':`Saved account default is ${saved.document.monthly_cap_usd} USD. Review your draft before saving again.`;}
async function saveTemplate(value:string){if(!canEditTemplate.value||!template.data.value||!value.trim()||!Number.isFinite(Number(value))||Number(value)<.01||['writing','confirming','unknown','conflict'].includes(templateMutation.phase.value))return;const repository=props.repository,update=costTemplateUpdate(template.data.value,value);templateMessage.value=null;templateIntent.value=value;store.revision.value++;await templateMutation.run(async signal=>{await guardWrite(repository,signal,canEditCostTemplate);await repository.setTemplate(update,signal);},signal=>repository.template(signal));}
async function checkTemplate(){await templateMutation.check();}
async function reconcileTemplate(){const repository=props.repository;await templateMutation.reconcile(signal=>repository.template(signal));}
function partitionConfirmation(repository:CostRepository){return async(signal:AbortSignal):Promise<CostPartitionConfirmation>=>{const [savedPolicy,savedBudget]=await Promise.all([repository.policy(signal),repository.budget(signal)]);return {policy:savedPolicy,budget:savedBudget};};}
function adoptPartition(saved:CostPartitionConfirmation,reconciled=false){budget.accept(saved.budget);policy.accept(saved.policy);partitionMessage.value=reconciled?'Budget sharing reloaded. Review it before editing again.':partitionMutation.acknowledged.value||partitionIntent.value&&costPartitionMatches(saved.policy,partitionIntent.value)?'Budget sharing saved.':'Budget sharing reloaded. We couldn’t confirm the previous change. Review the saved settings before editing again.';void loadReporting();void loadMonthlyReporting();void loadSummary();if(tab.value==='budget')void loadUserBudgets();}
async function savePartition(fields:CostPartitionFields){if(!canEditPartition.value||!policy.data.value||partitionUnresolved.value)return;const repository=props.repository,update={expected_lock_version:policy.data.value.lockVersion,fields:structuredClone(fields)};partitionIntent.value=update.fields;partitionMessage.value=null;store.revision.value++;await partitionMutation.run(async signal=>{await guardWrite(repository,signal,fresh=>canEditCostPartition(fresh,policy.data.value,budget.data.value));await repository.setPartition(update,signal);},partitionConfirmation(repository));}
async function checkPartition(){await partitionMutation.check();}
async function reconcilePartition(){await partitionMutation.reconcile(partitionConfirmation(props.repository));}
async function retryPartition(){await Promise.all([loadPolicy(),loadBudget()]);}
async function retryBudget(){await Promise.all([budget.status.value==='error'||budget.data.value?.explicit_cap_known===false?loadBudget():Promise.resolve(),policy.status.value==='error'?loadPolicy():Promise.resolve(),monthlyReporting.status.value==='error'?loadMonthlyReporting():Promise.resolve()]);}
function confirmation(repository:CostRepository,scoped:boolean){return async(signal:AbortSignal):Promise<CostBudgetConfirmation>=>{
 const [savedBudget,savedPolicy]=await Promise.all([repository.budget(signal),scoped?repository.policy(signal):Promise.resolve(null)]);
 if(!scoped&&savedBudget.explicit_cap_known===false)throw new Error('Couldn’t verify the saved cap.');
 return {budget:savedBudget,policy:savedPolicy,explicit:scoped?savedPolicy!.monthlyBudgetUsd:savedBudget.monthly_budget_usd??null};
};}
function adoptBudget(saved:CostBudgetConfirmation,reconciled=false){
 budget.accept(saved.budget);if(saved.policy)policy.accept(saved.policy);
 if(reconciled)capMessage.value='Saved settings reloaded. Review your draft before saving.';
 else if(capMutation.acknowledged.value||saved.explicit===capIntent.value?.value)capMessage.value=`Cap saved. Monthly cap: ${saved.explicit===null?'Inherited / default':costExactMoney(saved.explicit)}.`;
 else capMessage.value=`The saved budget is ${saved.explicit===null?'Inherited / default':costExactMoney(saved.explicit)}. Review your draft before saving again.`;
 void loadSummary();void loadEnforcement();void loadReporting();void loadMonthlyReporting();
 if(tab.value==='budget')void loadUserBudgets();
}
async function saveCap(value:number|null){
 if(!canEditCap.value||value!==null&&(!Number.isFinite(value)||value<.01)||['writing','confirming','unknown','conflict'].includes(capMutation.phase.value))return;
 const repository=props.repository,scoped=scopedCostOverride(host.data.value!),update:CostCapUpdate=scoped?{kind:'scoped',value,expectedLockVersion:policy.data.value!.lockVersion}:{kind:'tenant',value};
 capIntent.value={value,baseline:scoped?policy.data.value!.monthlyBudgetUsd:budget.data.value!.monthly_budget_usd??null};capMessage.value=null;
 store.revision.value++;await capMutation.run(async signal=>{await guardWrite(repository,signal,fresh=>canEditCostCap(fresh,budget.data.value,policy.data.value));await repository.setCap(update,signal);},confirmation(repository,scoped));
}
async function checkCap(){await capMutation.check();}
async function reconcileCap(){if(!host.data.value)return;await capMutation.reconcile(confirmation(props.repository,scopedCostOverride(host.data.value)));}
function userConfirmation(repository:CostRepository,id:string){return async(signal:AbortSignal):Promise<CostUserConfirmation>=>{
 const revision=store.revision.value;
 const [user,budgetSummary,currentEnforcement]=await Promise.all([repository.userBudget(id,signal),readUserBudgetRoster(repository,signal),host.data.value?.presentation==='package'&&supports('enforcement')?repository.enforcement(signal):Promise.resolve(null)]);
 if(user.explicit_cap_known===false)throw new Error('The saved explicit user cap could not be verified.');
 return {user,budgetSummary,enforcement:currentEnforcement,revision};
};}
function adoptUser(id:string,saved:CostUserConfirmation){
 if(!ready.value)return;const operation=userOperationFor(id);operation.current.accept(saved.user);
 if(saved.revision===store.revision.value){
  userBudgets.accept(saved.budgetSummary);
  acceptedUserBudgetRevision=saved.revision;
  if(saved.enforcement)enforcement.accept(saved.enforcement);
 }else if(acceptedUserBudgetRevision<store.revision.value){void loadUserBudgets();void loadEnforcement();}
 operation.message.value=operation.mutation.acknowledged.value||saved.user.monthly_budget_usd===operation.intended?'User cap saved.':`Saved user cap is ${saved.user.monthly_budget_usd===null?'Inherited / default':costExactMoney(saved.user.monthly_budget_usd)}. Review before saving again.`;
}
async function saveUser(id:string,value:number|null){
 const hostValue=host.data.value,operation=userOperationFor(id),row=userBudgetRows.value.find(row=>row.userId===id);
 if(['writing','confirming','unknown','conflict'].includes(operation.mutation.phase.value)||!ready.value||!hostValue||!canEditCostUser(hostValue,row,operation.current.data.value)||operation.current.status.value!=='ready'||value!==null&&(!Number.isFinite(value)||value<.01))return;
 const repository=props.repository;operation.intended=value;operation.message.value=null;
 store.revision.value++;await operation.mutation.run(async signal=>{
  const fresh=await guardWrite(repository,signal,next=>canEditCostUser(next,row,operation.current.data.value));let savedUser:CostUserBudget;
  try{savedUser=await repository.userBudget(id,signal);}
  catch{throw new CostMutationError('rejected','The saved user cap could not be checked. The update was not sent.');}
  operation.current.accept(savedUser);if(!canEditCostUser(fresh,row,savedUser))throw new CostMutationError('rejected','This user cap is read-only.');await repository.setUserCap(id,value,signal);
 },userConfirmation(repository,id));
}
async function checkUser(id:string){await userOperationFor(id).mutation.check();}
let reportingRange: CostRange | null = null;
async function load(){
 Object.values(reads).forEach(r=>r.abort());range.value='30d';tab.value=costTabFromLocation();hasSummary.value=false;reportingSettled.value=false;reportingRange=null;
 scopedCaching.unavailable();
 userBudgets.unavailable();acceptedUserBudgetRevision=-1;
 if(!ready.value)return;
 if (scopedCachingActive.value) summary.unavailable();
 else void loadSummary();
 if(tab.value!=='caching'&&tab.value!=='budget'){reportingRange=range.value;void loadReporting();}
 void loadMonthlyReporting();
 void loadBudget();
 void loadEnforcement();
 void loadPolicy();
 void loadTemplate();
}
function changeRange(value:CostRange){
 if(rangeDisabled.value)return;
 range.value=value;
 if (scopedCachingActive.value) summary.unavailable();
 else void loadSummary();
 if(tab.value!=='caching'){reportingRange=value;void loadReporting();}
}
const hostFailure = { state: 'error', heading: 'Couldn’t verify workspace access for Cost.', action: { label: 'Retry Cost workspace' } } satisfies ViewResultValue;
const costTabs = Object.entries(routedViews.cost.tabs).map(([id, { label }]) => ({ id, label }));
function changeTab(value: string | null) {
 if (!isCostTab(value) || value === tab.value) return;
 tab.value = value;
 const url = new URL(window.location.href);
 url.hash = value === 'overview' ? '' : value;
 window.history.replaceState(window.history.state, '', url);
}
watch([tab, ready], ([currentTab, isReady]) => {
 if (currentTab === 'caching' || currentTab === 'budget' || !isReady) return;
 if (props.repository.scopedCaching && (summary.status.value === 'unavailable' || summary.status.value === 'idle')) void loadSummary();
 if (reportingRange !== range.value) {
  reportingRange = range.value;
  void loadReporting();
 }
});
function readTabFromLocation() { tab.value = costTabFromLocation(); }
onMounted(() => window.addEventListener('hashchange', readTabFromLocation));
onBeforeUnmount(() => window.removeEventListener('hashchange', readTabFromLocation));
watch(()=>capMutation.result.value,saved=>{if(active&&saved)adoptBudget(saved,capMutation.phase.value==='reconciled');});
watch(()=>templateMutation.result.value,saved=>{if(active&&saved)adoptTemplate(saved,templateMutation.phase.value==='reconciled');});
watch(()=>partitionMutation.result.value,saved=>{if(active&&saved)adoptPartition(saved,partitionMutation.phase.value==='reconciled');});
const watchedUsers=new Set<string>(),userWatchStops:Array<()=>void>=[];
function observeUser(id:string){if(watchedUsers.has(id))return;watchedUsers.add(id);const operation=storedUserOperationFor(id);userWatchStops.push(watch(()=>operation.mutation.result.value,saved=>{if(active&&saved)adoptUser(id,saved);}));}
for(const id of userOperations.keys())observeUser(id);
watch(()=>props.repository,load,{immediate:true});onBeforeUnmount(()=>{active=false;userWatchStops.forEach(stop=>stop());Object.values(reads).forEach(r=>r.abort());userBudgets.abort();for(const operation of userOperations.values())operation.current.abort();});
watch([tab, ready, showUserBudgets, () => props.repository], ([currentTab, isReady, show]) => {
 if (currentTab === 'budget' && isReady && show) void loadUserBudgets(true);
 else if (!isReady || !show) userBudgets.unavailable();
}, { immediate: true });
watch([tab, range, ready, () => props.repository], ([currentTab]) => {
 if (currentTab !== 'caching' || !ready.value) scopedCaching.unavailable();
 else if (scopedCachingActive.value) void loadCaching();
}, { immediate: true });
holdStartupWhile(() => checkingHost.value || tab.value !== 'caching' && Object.values(reads).some(read => read.status.value === 'loading'));
</script>
<template>
 <div class="cost-workspace"><AcornPageContent :value="{ title: 'Cost', headingId: 'agents-page-heading' }" :tabs="costTabs" :active-tab="tab" tabs-label="Cost sections" @tabs-change-request="changeTab($event.detail.value)">
   <template v-if="(ready||checkingHost) && tab!=='budget' && !cachingUnavailable" #tab-controls><CostRangeControl :value="displayedRange" :disabled="rangeDisabled" :loading="rangeLoading" :scoped-caching="scopedCachingActive" @change="changeRange"/></template>
   <template #default="{ tab: panel }">
    <div v-show="panel===tab||panel==='overview'&&ready&&host.data.value?.presentation==='scoped'" :class="panel==='overview'?'cost-overview-sections':undefined">
     <LoadingStatus view v-if="checkingHost" message="Checking cost workspace…" />
     <AcornViewResult v-else-if="host.status.value==='error'||host.data.value?.state==='verification-error'" :value="hostFailure" @view-result-action-request="emit('retry-host')" />
     <AcornText v-else-if="host.data.value?.canManageTenant!==true" size="sm"><p>Only administrators can view costs here.</p></AcornText>
     <AcornText v-else-if="!host.data.value?.enabled" size="sm"><p>Cost is unavailable in this workspace.</p></AcornText>
     <AcornText v-else-if="host.data.value?.state==='target-selection'" size="sm" role="status"><p>Choose a workspace before loading cost.</p></AcornText>
     <LoadingStatus view v-else-if="!ready" :message="host.data.value?.state==='provisioning'?'Preparing cost workspace…':'Checking cost workspace…'" />
     <template v-else-if="host.data.value">
      <template v-if="panel==='overview'">
       <CostOverview v-if="panel===tab" :range="range" :host="host.data.value" :summary="scopedLoading?null:summary.data.value" :status="scopedLoading?'loading':summary.status.value" :error="summary.error.value" :enforcement-status="enforcement.status.value" @retry-summary="loadSummary">
        <template #range-reporting>
          <slot name="child-report" :range="range" :since="summary.data.value?.range === range ? summary.data.value.since : null"
            :period-unavailable="summary.status.value === 'error'" :show-child-rows="(value: boolean) => hasChildReportRows = value" />
          <CostReportingPanel v-if="host.data.value.presentation==='scoped'&&host.data.value.pooledBudgets" :host="host.data.value" :report="reporting.data.value" :status="reporting.status.value" :error="reporting.error.value" :range="range" :budget="budget.data.value" :budget-status="budget.status.value" :hide-account-table="hasChildReportRows" @retry="loadReporting"/>
        </template>
       </CostOverview>
      </template>
      <template v-else-if="panel==='budget'">
       <CostBudgetPanel :host="host.data.value" :budget="budget.data.value" :budget-status="budget.status.value" :budget-error="budget.error.value" :policy="policy.data.value" :policy-status="policy.status.value" :policy-error="policy.error.value" :reporting="monthlyReporting.data.value" :reporting-status="monthlyReporting.status.value" :can-edit="canEditCap" :mutation="capMutation" :message="capMessage" @save="saveCap" @check="checkCap" @reconcile="reconcileCap" @retry-budget="retryBudget"/>
       <CostPartition v-if="showPartition" :host="host.data.value" :policy="policy.data.value" :budget="budget.data.value" :policy-status="policy.status.value" :budget-status="budget.status.value" :reporting-status="monthlyReporting.status.value" :can-edit="canEditPartition" :mutation="partitionMutation" :message="partitionMessage" @update="savePartition" @check="checkPartition" @reconcile="reconcilePartition" @retry="retryPartition"/>
       <CostAccountDefault v-if="showAccountDefault" :template="template.data.value" :status="template.status.value" :error="template.error.value" :can-edit="canEditTemplate" :mutation="templateMutation" :message="templateMessage" @save="saveTemplate" @check="checkTemplate" @reconcile="reconcileTemplate" @retry="loadTemplate"/>
       <CostBudgetUsers :host="host.data.value" :show="showUserBudgets" :rows="userBudgetRows" :status="userBudgets.status.value" :enforcement-status="enforcement.status.value" :repository="repository" :operation-for="userOperationFor" :prepare-user="prepareUser" @retry-user-budgets="loadUserBudgets()" @retry-enforcement="loadEnforcement" @save-user="saveUser" @check-user="checkUser"/>
      </template>
      <CostCaching v-else-if="panel==='caching'" :summary="cachingReport" :status="cachingStatus" :range="displayedRange" :mode="cachingMode" :scope-label="scopedCachingActive ? repository.cachingScopeLabel : undefined" @retry="loadCaching" />
      <CostBreakdown v-else-if="panel===tab" :host="host.data.value" :summary="scopedLoading?null:summary.data.value" :status="scopedLoading?'loading':summary.status.value" :error="summary.error.value" :show-user-budgets="showUserBudgets" :range="range" :repository="repository" :operation-for="userOperationFor" :prepare-user="prepareUser" @retry-summary="loadSummary">
      </CostBreakdown>
     </template>
    </div>
   </template>
   </AcornPageContent></div>
</template>
