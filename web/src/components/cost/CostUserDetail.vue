<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import {computed,onBeforeUnmount,ref,watch} from 'vue';
import {AcornBox,AcornButton,AcornDataTable,AcornDialog,AcornModelChip,AcornStack} from '@es-agentflow/acorn-ui-vue';
import type {AcornDataTableInstance,DataTableSort,DataTableValue,DialogOpenChangeDetail} from '@es-agentflow/acorn-ui-vue';
import type { UsageByModel } from "../../lib/responses/usage.ts";
import {AcornHeading,AcornText} from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import {costCount,costMoney} from '../../lib/cost';
import type {CostRange,CostRepository,CostUserBreakdown} from '../../lib/cost';
import {createCostRead} from '../../lib/cost-requests';
import {sortedCostRows} from '../../lib/cost-breakdown';
import {withModelLabels} from '../../lib/model-display';
const props=defineProps<{open:boolean;userId:string;range:CostRange;repository:CostRepository;returnFocus:HTMLElement|null}>();
const emit=defineEmits<{close:[]}>();
type ModelRow = UsageByModel & { label: string };
const ModelDataTable=AcornDataTable as new()=>AcornDataTableInstance<ModelRow>;
const read=createCostRead<CostUserBreakdown>(),sort=ref<DataTableSort|null>(null);
const rows=computed(()=>sortedCostRows(withModelLabels((read.data.value?.by_model??[]).filter(row=>row.cost_usd>0||row.requests>0)),sort.value,(row,column)=>column==='cost'?row.cost_usd:column==='model'?row.label:row.provider));
const table=computed<DataTableValue<ModelRow>>(()=>({label:'User model costs',rows:rows.value,rowKey:row=>JSON.stringify([row.provider,row.model]),columns:[{id:'model',label:'Model',value:row=>row.label,identity:true,sortable:true,minWidth:'14rem'},{id:'provider',label:'Provider',value:row=>row.provider,sortable:true,minWidth:'10rem'},{id:'cost',label:'Cost',value:row=>row.cost_usd,sortable:true,alignment:'end',minWidth:'7rem'}],sort:sort.value,emptyMessage:'This user has no model usage in the selected range.'}));
async function load(){await read.load(signal=>props.repository.userDetail(props.userId,props.range,signal));}
function change(event:CustomEvent<DialogOpenChangeDetail>){if(!event.detail.open)emit('close');}
watch(()=>[props.open,props.userId,props.range,props.repository],()=>{read.abort();sort.value=null;if(props.open)void load();},{immediate:true});onBeforeUnmount(()=>read.abort());
</script>
<template>
 <AcornDialog :open="open" controlled :close-on-outside-pointer="true" :final-focus-element="returnFocus" @dialog-open-change="change"><section data-acorn-dialog-content class="cost-user-dialog">
  <header><AcornHeading size="sm"><h2 data-acorn-dialog-title>{{userId}} usage details</h2></AcornHeading><AcornButton variant="ghost" size="sm"><button type="button" data-acorn-dialog-close aria-label="Close user usage details" @click="emit('close')"><AppIcon name="action.close" data-acorn-button-icon="start"/></button></AcornButton></header>
  <div data-acorn-dialog-body><AcornBox><AcornStack>
   <LoadingStatus v-if="read.status.value==='loading'" message="Loading user details…" />
   <template v-else-if="read.status.value==='error'"><AcornText size="sm" role="alert"><p>User usage details unavailable. {{read.error.value}}</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="load">Retry user details</button></AcornButton></template>
   <template v-else-if="read.data.value"><AcornText size="sm"><p>{{costCount(read.data.value.totals.requests)}} requests · {{costMoney(read.data.value.totals.cost_usd)}} in the selected range</p></AcornText>
    <ModelDataTable data-responsive-table-policy="userModelCosts" :value="table" @data-table-sort-request="sort=$event.detail"><template #cell="{row,columnId,value}"><AcornModelChip v-if="columnId==='model' && row.model?.trim()" :model="row.model" :label="row.label" :provider="row.provider??undefined" presentation="inline" /><span v-else-if="columnId==='cost'" data-acorn-table-numeric>{{costMoney(value as number)}}</span><span v-else>{{value||'—'}}</span></template></ModelDataTable>
   </template>
  </AcornStack></AcornBox></div>
  <!-- eslint-disable-next-line acorn/header-close-dismissal -- CP02 exercises both header and footer dismissal and focus restoration. -->
  <footer><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('close')">Close</button></AcornButton></footer>
 </section></AcornDialog>
</template>
