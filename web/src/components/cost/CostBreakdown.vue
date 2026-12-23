<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import {computed,ref} from 'vue';
import {AcornBox,AcornButton,AcornChart,AcornContentSection,AcornInlineAlert,AcornReportCard,AcornStack} from '@es-agentflow/acorn-ui-vue';
import {AcornViewResult,type ChartValue,type ViewResultValue} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import ReportEmptyState from '../reports/ReportEmptyState.vue';
import {costRanges,type CostHost,type CostRange,type CostRepository,type CostSummary} from '../../lib/cost';
import type {CostReadStatus} from '../../lib/cost-requests';
import {costModelRows,costAgentRows,costUserRows,type CostChartRow,type CostUserRow} from '../../lib/cost-breakdown';
import {costReportCurrency,costReportLocale} from '../../lib/cost-report-formatting';
import {groupChartModels,modelChartLegend} from '../../lib/model-chart-colors';
import CostChartValues from './CostChartValues.vue';
import CostUserTable from './CostUserTable.vue';
import CostUserDetail from './CostUserDetail.vue';
import type {CostUserOperation} from '../../lib/cost-user-budget';
const props=defineProps<{host:CostHost;summary:CostSummary|null;status:CostReadStatus;error:string|null;showUserBudgets:boolean;range:CostRange;repository:CostRepository;operationFor:(id:string)=>CostUserOperation;prepareUser:(id:string)=>void}>();
const emit=defineEmits<{'retry-summary':[]}>();
const models=computed(()=>props.summary?costModelRows(props.summary,props.host.presentation):[]),agents=computed(()=>props.summary?costAgentRows(props.summary,props.host.presentation):[]);
const users = computed(() => props.summary ? costUserRows(props.summary, null, props.host.presentation) : []);
const refreshResult = computed<ViewResultValue>(() => {
 const summary = props.summary;
 if (props.status !== 'loading' || !summary || summary.range === props.range) return { state: 'ready' };
 const previousRange = costRanges.find(range => range.value === summary.range)?.label;
 const selectedRange = costRanges.find(range => range.value === props.range)?.label;
 return { state: 'refreshing', heading: `Showing ${previousRange} while ${selectedRange} loads.` };
});
const modelRows = computed(() => [
 ...groupChartModels(models.value.filter(row => row.id !== 'other')),
 ...models.value.filter(row => row.id === 'other'),
]);
const modelChart = computed(() => chart(modelRows.value));
const modelLegend = computed(() => modelChartLegend(modelRows.value, 'row'));
const agentChart = computed(() => chart(agents.value));
const activity=computed(()=>Boolean(props.summary&&(props.summary.totals.requests>0||props.summary.totals.cost_usd!==0||props.summary.totals.total_tokens>0)));
const selected=ref<{id:string;button:HTMLButtonElement}|null>(null),detailOpen=ref(false),tableHeading=ref<HTMLHeadingElement|null>(null);
const canInspect=computed(()=>props.host.presentation==='package'&&props.host.capabilities.includes('userDetail'));
const finalFocus=computed(()=>users.value.some(row=>row.userId===selected.value?.id)&&selected.value?.button.isConnected?selected.value.button:tableHeading.value);
function inspect(row:CostUserRow,button:HTMLButtonElement){if(canInspect.value&&row.userId){selected.value={id:row.userId,button};detailOpen.value=true;}}
function chart(rows:CostChartRow[]):ChartValue{return {series:[{id:'cost',label:'Cost'}],data:rows.map(({id,label,cost,color})=>({id,label,color,values:{cost}}))};}
</script>
<template>
 <AcornStack data-composition-type="report">
  <LoadingStatus view v-if="status==='loading'&&!summary" message="Loading cost breakdown…" />
  <AcornInlineAlert v-else-if="status==='error'" tone="critical" announcement="assertive" actions-layout="inline">
   <div data-acorn-inline-alert-message><AcornText size="sm"><p>Cost breakdown unavailable. {{error}}</p></AcornText></div>
   <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('retry-summary')">Retry cost breakdown</button></AcornButton></div>
  </AcornInlineAlert>
  <AcornText v-else-if="status==='unavailable'" size="sm"><p>Historical cost summaries are unavailable in this workspace.</p></AcornText>
  <AcornViewResult v-else-if="summary" :value="refreshResult"><AcornStack>
   <div class="cost-breakdown-charts">
    <AcornReportCard variant="chart" :representations="['chart', 'table']" view-switch-size="compact" role="region" aria-label="By model">
     <AcornHeading slot="heading" size="sm"><h2>By model</h2></AcornHeading>
     <AcornChart v-if="models.length" kind="donut" label="Model cost share" :value="modelChart" :config="{legend:models.length>1?'plain':'none',legendItems:modelLegend,dataTable:'accessible'}" :number-format="costReportCurrency" :locale="costReportLocale"/>
     <AcornText v-else-if="activity" size="sm"><p>No positive model cost is available for recorded activity.</p></AcornText>
     <ReportEmptyState v-else :value="{ heading: 'No model usage yet', headingLevel: 3 }" />
     <CostChartValues v-if="models.length" slot="drilldown" :value="chart(models)" label="Model cost values" row-heading="Model"/>
    </AcornReportCard>
    <AcornReportCard variant="chart" :representations="['chart', 'table']" view-switch-size="compact" role="region" aria-label="By agent">
     <AcornHeading slot="heading" size="sm"><h2>By agent</h2></AcornHeading>
     <AcornChart v-if="agents.length" kind="bar" label="Agent costs" :value="agentChart" :config="{legend:'none',dataTable:'accessible',axes:'both',grid:'horizontal'}" :number-format="costReportCurrency" :locale="costReportLocale"/>
     <AcornText v-else-if="activity" size="sm"><p>No positive agent cost is available for recorded activity.</p></AcornText>
     <ReportEmptyState v-else :value="{ heading: 'No agent usage yet', headingLevel: 3 }" />
     <CostChartValues v-if="agents.length" slot="drilldown" :value="agentChart" label="Agent cost values" row-heading="Agent"/>
    </AcornReportCard>
   </div>
    <AcornContentSection v-if="showUserBudgets" body-surface="framed" role="region" aria-label="By user"><AcornBox><AcornStack>
     <AcornHeading size="sm"><h2 ref="tableHeading" tabindex="-1">By user</h2></AcornHeading>
     <CostUserTable kind="usage" :rows="users" :presentation="host.presentation" :can-inspect="canInspect" :empty-message="activity?'Per-user detail is unavailable for recorded activity.':'No user usage yet'" :host="host" :repository="repository" :operation-for="operationFor" :prepare-user="prepareUser" :fallback-focus="tableHeading" @inspect="inspect"/>
    </AcornStack></AcornBox></AcornContentSection>
  </AcornStack></AcornViewResult>
 </AcornStack>
 <Teleport to="body"><CostUserDetail v-if="selected" :open="detailOpen" :user-id="selected.id" :range="range" :repository="repository" :return-focus="finalFocus" @close="detailOpen=false"/>
 </Teleport>
</template>
