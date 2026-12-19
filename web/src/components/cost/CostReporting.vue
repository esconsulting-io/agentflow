<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import {computed,ref,watch} from 'vue';
import {AcornBox,AcornButton,AcornContentSection,AcornDataTable,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import type {AcornDataTableInstance,DataTableColumn,DataTableSort,DataTableValue} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import type {CostBudget,CostHost,CostRange,CostReporting} from '../../lib/cost';
import type {CostReadStatus} from '../../lib/cost-requests';
import {costCount} from '../../lib/cost';
import {costExactMoney} from '../../lib/cost-budget';
import {costReportingView,type CostAccountRow} from '../../lib/cost-reporting';
import {sortedCostRows} from '../../lib/cost-breakdown';
import TableRecordIdentity from '../tables/TableRecordIdentity.vue';
import ReportEmptyState from '../reports/ReportEmptyState.vue';
import MetricCard from '../reports/MetricCard.vue';
const props=defineProps<{host:CostHost;report:CostReporting|null;status:CostReadStatus;error:string|null;range:CostRange;budget:CostBudget|null;budgetStatus:CostReadStatus;hideAccountTable?:boolean}>();
const emit=defineEmits<{retry:[]}>();
const AccountDataTable=AcornDataTable as new()=>AcornDataTableInstance<CostAccountRow>;
const title=computed(()=>props.host.target?.subject_type==='hq_pool'?'HQ account rollup':props.host.target?.subject_type==='account'?'Selected account':'Account portfolio');
const view=computed(()=>props.report?costReportingView(props.host,props.report,props.budgetStatus==='ready'?props.budget:null):null);
const sort=ref<DataTableSort|null>(null),page=ref(1);
const columns:DataTableColumn<CostAccountRow>[]=[{id:'account',label:'Account',value:row=>row.name,identity:true,minWidth:'14rem',sortable:true},{id:'cost',label:'Cost',value:row=>row.cost,alignment:'end',minWidth:'7rem',sortable:true},{id:'requests',label:'Requests',value:row=>row.requests,alignment:'end',minWidth:'7rem',sortable:true}];
const rows=computed(()=>view.value?.rows??[]),pages=computed(()=>Math.max(1,Math.ceil(rows.value.length/20))),paginated=computed(()=>rows.value.length>20);
const ordered=computed(()=>sortedCostRows(rows.value,sort.value,(row,id)=>columns.find(col=>col.id===id)?.value(row)));
const table=computed<DataTableValue<CostAccountRow>>(()=>({label:'Account costs',identitySize:'compact',rows:paginated.value?ordered.value.slice((page.value-1)*20,page.value*20):ordered.value,rowKey:row=>row.key,columns,sort:sort.value,emptyMessage:'No account attribution rows were returned.'}));
function changeSort(event:CustomEvent<DataTableSort|null>){sort.value=event.detail;page.value=1;}
watch(()=>rows.value,()=>page.value=Math.min(page.value,pages.value));
const windowText=computed(()=>props.report?`${props.report.since.slice(0,10)} to ${props.report.before.slice(0,10)}`:'Unavailable');
</script>
<template>
 <section role="region" :aria-label="title" :aria-busy="status==='loading'"><AcornContentSection layout="stacked" body-surface="framed"><AcornHeading slot="heading" size="lg"><h3>{{title}}</h3></AcornHeading><AcornBox><AcornStack>
  <LoadingStatus v-if="status==='loading'&&!report" message="Loading account reporting…" />
  <template v-else-if="status==='error'"><AcornText size="sm" role="alert"><p>Account reporting unavailable. {{error}}</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('retry')">Retry reporting</button></AcornButton></template>
  <AcornText v-else-if="status==='unavailable'" size="sm"><p>Account reporting is unavailable in this workspace.</p></AcornText>
  <template v-else-if="view&&report">
   <AcornText size="sm"><p>Reporting window: {{windowText}}{{range==='all'?' · bounded to 365 days; historical All time may include earlier usage.':'.'}}</p></AcornText>
   <div class="cost-range-metrics" role="group" aria-label="Account cost totals"><MetricCard v-for="metric in view.metrics" :key="metric.label" :label="metric.label" :value="metric.value===null?'Unavailable':costExactMoney(metric.value)"/></div>
   <AcornText v-if="view.incomplete" size="sm" role="status"><p>Reporting is incomplete. {{view.notes.join('. ')}}</p></AcornText>
   <AcornText size="sm" tone="secondary"><p>{{host.target?.subject_type==='account'?'Account spend is direct attribution. The cap and unspent amount belong to the resolved funder; unspent cap is before reservations and is not admission headroom.':host.target?.subject_type==='hq_pool'?'HQ direct and descendant attribution are reporting amounts. Inclusive total can include independently funded descendants and differs from the pool’s recorded monthly spend.':'Reporting projection: current through the latest completed rollup batch. This portfolio is not a single enforcement pool.'}}</p></AcornText>
   <template v-if="host.target?.subject_type!=='account' && !hideAccountTable">
    <AccountDataTable data-responsive-table-policy="accountCosts" :value="table" @data-table-sort-request="changeSort">
     <template #state="{ message }"><ReportEmptyState :value="{ heading: message, headingLevel: 3 }" /></template>
     <template #cell="{row,columnId,value}"><template v-if="columnId==='account'"><TableRecordIdentity :name="row.name" icon="navigation.scope" /><AcornText v-if="row.name!==row.id" tone="secondary"><span class="cost-account-identity">{{row.id}}</span></AcornText></template><span v-else data-acorn-table-numeric>{{columnId==='requests'?costCount(value as number|null):costExactMoney(value as number|null)}}</span></template>
    </AccountDataTable>
    <div v-if="paginated" class="cost-pagination" role="group" aria-label="Account cost pages"><AcornText size="sm"><p>{{(page-1)*20+1}}–{{Math.min(page*20,rows.length)}} of {{rows.length}} · Page {{page}} of {{pages}}</p></AcornText><AcornButton v-for="item in [{label:'First page',target:1},{label:'Previous page',target:page-1},{label:'Next page',target:page+1},{label:'Last page',target:pages}]" :key="item.label" variant="secondary" size="sm"><button type="button" :disabled="item.label==='First page'||item.label==='Previous page'?page===1:page===pages" @click="page=item.target">{{item.label}}</button></AcornButton></div>
   </template>
  </template>
 </AcornStack></AcornBox></AcornContentSection></section>
</template>
