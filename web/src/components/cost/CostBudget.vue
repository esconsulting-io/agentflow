<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import {computed,nextTick,ref,watch} from 'vue';
import {AcornBox,AcornButton,AcornChart,AcornContentSection,AcornForm,AcornFormField,AcornInformationList,AcornInlineAlert,AcornInput,AcornMetric,AcornStack} from '@es-agentflow/acorn-ui-vue';
import type {ChartConfig,ChartValue} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import MetricCard from '../reports/MetricCard.vue';
import type {CostBudget,CostBudgetConfirmation,CostHost,CostPolicy,CostReporting} from '../../lib/cost';
import type {CostReadStatus} from '../../lib/cost-requests';
import type {CostMutation} from '../../lib/cost-mutations';
import {costAmount,costExactMoney,parseCostCap,reportedCostMonth,sameCostSubject,scopedCostOverride} from '../../lib/cost-budget';
const props=defineProps<{host:CostHost;budget:CostBudget|null;budgetStatus:CostReadStatus;budgetError:string|null;policy:CostPolicy|null;policyStatus:CostReadStatus;policyError:string|null;reporting:CostReporting|null;reportingStatus:CostReadStatus;canEdit:boolean;mutation:CostMutation<CostBudgetConfirmation>;message:string|null}>();
const emit=defineEmits<{save:[value:number|null];check:[];reconcile:[];'retry-budget':[]}>();
const root=ref<HTMLElement|null>(null);
const sectionHeading=ref<HTMLElement|null>(null),reloadButton=ref<HTMLButtonElement|null>(null);let reloadReturn=false;
const editing=ref(false),draft=ref(''),validation=ref<string|null>(null),editButton=ref<HTMLButtonElement|null>(null),input=ref<HTMLInputElement|null>(null);
const busy=computed(()=>['writing','confirming'].includes(props.mutation.phase.value)),unresolved=computed(()=>['unknown','conflict'].includes(props.mutation.phase.value));
const scoped=computed(()=>scopedCostOverride(props.host));
const explicit=computed(()=>scoped.value?props.policy?.monthlyBudgetUsd??null:props.budget?.monthly_budget_usd??null);
const cap=computed(()=>costAmount(props.budget?.primary_budget?.effective_cap_usd??props.budget?.effective_monthly_budget_usd,props.budget?.primary_budget?.effective_cap_usd_exact));
const pooled=computed(()=>props.host.presentation==='scoped'&&props.host.target?.subject_type==='account'&&props.budget?.primary_budget?.subject.subject_type==='hq_pool'&&!sameCostSubject(props.host.target,props.budget.primary_budget.subject));
const unavailable=computed(()=>props.budgetStatus==='error'||scoped.value&&props.policyStatus==='error');
const notEnrolled=computed(()=>props.host.pooledBudgets&&props.host.target?.subject_type==='tenant'&&props.budgetStatus==='error'&&props.reporting?.primary_budget.authority_status==='not_enrolled'&&props.reporting.primary_budget.enforcement_error===props.budgetError);
const title=computed(()=>pooled.value?'Shared HQ pool budget':props.host.pooledBudgets&&props.host.target?.subject_type==='tenant'?'Tenant budget for unscoped requests':props.host.target?.subject_type==='hq_pool'?'HQ pool budget':scoped.value?'Account budget':'Budget limits');
const explicitKnown=computed(()=>scoped.value||props.budget?.explicit_cap_known!==false);
const explicitLabel=computed(()=>pooled.value?'Stored account override':'Explicit cap');
const explicitValue=computed(()=>!explicitKnown.value?'Current override could not be verified.':explicit.value===null?pooled.value?'Inherited / default':'Inherited / default cap':costExactMoney(explicit.value));
const funder=computed(()=>{const subject=props.budget?.primary_budget.subject;if(!subject)return '—';const kind=subject.subject_type==='hq_pool'?'HQ pool':subject.subject_type==='tenant'?'Tenant':subject.subject_type==='account'?'Account':subject.subject_type;return [subject.provider.charAt(0).toUpperCase()+subject.provider.slice(1),kind,subject.display_name||subject.subject_id].join(' · ');});
const fineCap=computed(()=>cap.value!==null&&Number(cap.value.toFixed(2))!==cap.value);
const diagnostics=computed(()=>{
 const primary=props.budget?.primary_budget;
 return primary&&props.host.presentation==='scoped'?[{label:'Spent',amount:primary.committed_cost_usd,exact:primary.committed_cost_usd_exact},{label:'In flight',amount:primary.unsettled_reserved_usd,exact:primary.unsettled_reserved_usd_exact},{label:'Allocated',amount:primary.outstanding_granted_usd,exact:primary.outstanding_granted_usd_exact},{label:'Held',amount:primary.retained_recovery_usd,exact:primary.retained_recovery_usd_exact}].filter(part=>part.amount>0):[];
});
const month=computed(()=>reportedCostMonth(props.host,props.budget,props.reportingStatus==='ready'?props.reporting:null));
const monthPercent=computed(()=>cap.value!==null&&cap.value>0&&month.value.value!==null?month.value.value/cap.value*100:null);
const monthLoading = computed(() => props.budgetStatus === 'loading' || props.reportingStatus === 'loading');
const recordedSpend = computed(() => costExactMoney(month.value.value, month.value.exact));
const budgetDescription = computed(() => {
 const primary = props.host.presentation === 'package' ? props.budget?.primary_budget
  : props.reportingStatus === 'ready' ? props.reporting?.primary_budget : undefined;
 const remaining = costAmount(primary?.remaining_usd, primary?.remaining_usd_exact);
 if (remaining === null) return 'Budget remaining unavailable';
 const amount = costExactMoney(remaining, typeof primary?.remaining_usd_exact === 'string' ? primary.remaining_usd_exact : null);
 return monthPercent.value === null ? `${amount} remaining` : `${amount} of ${costExactMoney(cap.value, props.budget?.primary_budget.effective_cap_usd_exact)} remaining`;
});
const budgetDonutConfig = {
 legend: 'none', toolbar: 'none', tooltip: { enabled: false },
 donut: { center: 'none', expand: false }, radial: { hole: 0.58 },
} satisfies ChartConfig;
const budgetDonut = computed<ChartValue | null>(() => {
 const spent = month.value.value;
 const limit = cap.value;
 if (spent === null || spent < 0 || limit === null || limit <= 0) return null;
 const recorded = Math.min(spent, limit);
 const usage = spent / limit;
 const recordedColor = usage >= 0.9 ? 'var(--acorn-badge-inline-danger-foreground)'
  : usage >= 0.6 ? 'var(--acorn-badge-inline-warning-foreground)' : 'var(--acorn-chart-series-1)';
 return {
  series: [{ id: 'cost', label: 'Monthly cap' }],
  data: [
   { id: 'recorded', label: 'Recorded spend', values: { cost: recorded }, color: recordedColor },
   { id: 'unrecorded', label: 'Cap not recorded as spend', values: { cost: limit - recorded }, color: 'var(--acorn-app-border-color)' },
  ],
 };
});
async function open(){if(!props.canEdit||busy.value||unresolved.value)return;draft.value=explicit.value===null?'':String(explicit.value);validation.value=null;editing.value=true;await nextTick();input.value?.focus();}
async function cancel(){if(busy.value)return;editing.value=false;validation.value=null;await nextTick();editButton.value?.focus();}
function submit(){if(!props.canEdit||busy.value||unresolved.value)return;const parsed=parseCostCap(draft.value);if(!parsed.ok){validation.value=parsed.message;input.value?.focus();return;}validation.value=null;emit('save',parsed.value);}
function reloadBudget(){reloadReturn=document.activeElement===document.body||Boolean(root.value?.contains(document.activeElement));emit('retry-budget');}
watch(()=>[props.budgetStatus,props.policyStatus,props.budget?.explicit_cap_known,props.canEdit],async()=>{if(!reloadReturn||props.budgetStatus==='loading'||scoped.value&&props.policyStatus==='loading')return;reloadReturn=false;await nextTick();if(document.activeElement===document.body||root.value?.contains(document.activeElement))(props.canEdit?editButton.value:reloadButton.value??sectionHeading.value)?.focus({preventScroll:true});});
watch(()=>props.message,async message=>{if(!message?.startsWith('Cap saved.'))return;const focusBefore=document.activeElement,returnFocus=editing.value&&(focusBefore===document.body||Boolean(root.value?.contains(focusBefore)));editing.value=false;validation.value=null;if(returnFocus){await nextTick();if(editButton.value?.isConnected&&(document.activeElement===focusBefore||document.activeElement===document.body))editButton.value.focus();}});
</script>
<template>
 <section ref="root" role="region" aria-label="Budget settings"><div class="cost-overview-sections">
 <section role="region" aria-label="Monthly budget use" :aria-busy="monthLoading">
  <AcornContentSection v-if="monthLoading || month.value === null" body-surface="framed">
   <AcornHeading slot="heading" size="lg"><h2>Calendar month budget use</h2></AcornHeading>
   <AcornBox>
    <LoadingStatus v-if="monthLoading" message="Loading monthly budget use…" />
    <AcornText v-else size="sm"><p>Recorded spend for this calendar month is unavailable.</p></AcornText>
   </AcornBox>
  </AcornContentSection>
  <MetricCard
   v-else tile class="cost-monthly-use-tile"
   :label="monthPercent === null ? 'Recorded this month' : 'Monthly budget use'"
   :value="monthPercent === null ? recordedSpend : `${monthPercent.toFixed(1)}%`"
   :description="budgetDescription"
   :info="monthPercent === null ? 'Recorded spend in the current calendar month.' : 'Recorded spend as a share of the effective calendar-month cap. Pending requests and amounts set aside for accounts can reduce the budget left to spend.'"
  >
   <template v-if="monthPercent !== null" #graph>
    <div class="cost-monthly-use-graph" role="img" :aria-label="`Recorded this month: ${recordedSpend}`">
     <AcornChart v-if="budgetDonut" class="cost-monthly-use-donut" kind="donut" label="Recorded spend against the monthly cap"
      :value="budgetDonut" :config="budgetDonutConfig" aria-hidden="true" inert />
     <AcornText size="xs" tone="secondary"><span>Recorded</span></AcornText>
     <AcornText size="xs" tone="secondary"><span>{{ recordedSpend }}</span></AcornText>
    </div>
   </template>
  </MetricCard>
 </section>
 <AcornContentSection layout="stacked" body-surface="plain" aria-label="Budget limits">
 <AcornHeading slot="heading" size="lg"><h2 ref="sectionHeading" tabindex="-1">{{title}}</h2></AcornHeading>
 <div class="cost-peer-cards">
 <AcornContentSection body-surface="framed" stretch-body role="region" aria-label="Monthly cap">
 <AcornBox><AcornStack>
 <AcornHeading size="sm"><h3>Monthly cap</h3></AcornHeading>
 <div class="cost-cap-layout"><AcornStack>
  <LoadingStatus v-if="budgetStatus==='loading'||scoped&&policyStatus==='loading'" message="Loading budget settings…" />
  <AcornText v-else-if="budgetStatus==='unavailable'" size="sm"><p>Budget settings are unavailable in this workspace.</p></AcornText>
  <template v-else-if="notEnrolled"><AcornText size="sm"><p>No organization budget is active this month. If chat budget enforcement is on, requests outside an account need an active organization budget.</p></AcornText></template>
  <template v-else-if="unavailable"><AcornInlineAlert tone="critical" announcement="assertive" actions-layout="inline"><div data-acorn-inline-alert-message><AcornText size="sm"><p>Budget enforcement unavailable. {{budgetError||policyError}}</p></AcornText></div><div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button ref="reloadButton" type="button" @click="reloadBudget">Retry budget</button></AcornButton></div></AcornInlineAlert></template>
  <template v-else-if="budget">
   <AcornMetric v-if="!editing" :label="mutation.phase.value==='unknown'?'Last confirmed cap':'Effective monthly cap'" :formatted-value="costExactMoney(cap,budget.primary_budget.effective_cap_usd_exact)"/>
   <template v-if="!explicitKnown"><AcornText size="sm"><p>Reload saved budget settings before editing.</p></AcornText><AcornButton variant="secondary" size="sm"><button ref="reloadButton" type="button" :disabled="busy||unresolved" @click="reloadBudget">Reload budget settings</button></AcornButton></template>
   <AcornText v-if="fineCap&&!editing" size="sm"><p>Exact effective cap: {{budget.primary_budget.effective_cap_usd_exact}} USD</p></AcornText>
   <AcornText v-if="pooled" size="sm"><p>This account uses its HQ pool. Edit the cap in the HQ workspace.</p></AcornText>
  </template>
  <AcornText v-if="message&&!message.startsWith('Cap saved.')" size="sm" role="status"><p>{{message}}</p></AcornText>
  <span v-else-if="message&&!editing" class="sr-only" role="status" aria-atomic="true">Cap saved.</span>
  <AcornText v-if="mutation.phase.value==='rejected'" size="sm" role="alert"><p>{{mutation.error.value}}</p></AcornText>
  <template v-if="mutation.phase.value==='unknown'"><AcornText size="sm" role="alert"><p>We couldn’t confirm the cap change. Check the saved budget before editing again.</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('check')">Check saved budget</button></AcornButton></template>
  <template v-else-if="mutation.phase.value==='conflict'"><AcornText size="sm" role="alert"><p>{{mutation.error.value}}</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('reconcile')">Reload saved policy</button></AcornButton></template>
  <span v-if="busy&&editing" class="sr-only" role="status">{{mutation.phase.value==='writing'?'Saving cap…':'Checking saved budget…'}}</span><LoadingStatus v-else-if="busy" :message="mutation.phase.value==='writing'?'Saving cap…':'Checking saved budget…'" />
  <AcornForm v-if="editing" layout="vertical" control-size="sm"><form @submit.prevent="submit" @keydown.esc.prevent="cancel"><AcornStack>
   <AcornInput><AcornFormField label="Monthly LLM budget cap in USD" help-text="Leave blank to use the default cap." :error-message="validation||''"><input ref="input" v-model="draft" type="text" inputmode="decimal" placeholder="e.g. 100.00" :aria-invalid="validation?'true':undefined" :disabled="busy||mutation.phase.value==='unknown'||!canEdit" @input="validation=null"></AcornFormField></AcornInput>
   <div class="cost-budget-actions"><AcornButton variant="secondary" size="sm"><button type="button" :disabled="busy" @click="cancel">Cancel</button></AcornButton><AcornButton variant="primary" size="sm" :loading="busy"><button type="submit" :disabled="busy||unresolved||!canEdit">Save cap</button></AcornButton></div>
  </AcornStack></form></AcornForm>
 </AcornStack><AcornButton v-if="!editing" variant="secondary" size="sm"><button ref="editButton" type="button" :disabled="!canEdit||busy||unresolved" @click="open">Edit cap</button></AcornButton></div>
 </AcornStack></AcornBox>
 </AcornContentSection>
 <AcornContentSection v-if="budget&&!unavailable" body-surface="framed" stretch-body role="region" aria-label="Funding source">
  <AcornBox><AcornStack>
   <AcornHeading size="sm"><h3>Funding source</h3></AcornHeading>
   <AcornInformationList><dl aria-label="Funding source details"><div><dt>{{explicitLabel}}</dt><dd>{{explicitValue}}</dd></div><div><dt>Funder</dt><dd>{{funder}}</dd></div></dl></AcornInformationList>
   <AcornInformationList v-if="diagnostics.length"><dl aria-label="Budget authorization diagnostics"><div v-for="part in diagnostics" :key="part.label"><dt><AcornText size="sm"><span>{{part.label}}</span></AcornText></dt><dd><AcornText size="sm"><span>{{costExactMoney(part.amount,part.exact)}}</span></AcornText></dd></div></dl></AcornInformationList>
  </AcornStack></AcornBox>
 </AcornContentSection>
 </div>
 </AcornContentSection>
 </div></section>
</template>
