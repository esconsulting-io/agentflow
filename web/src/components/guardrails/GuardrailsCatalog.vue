<script setup lang="ts">
import CollectionLoadingState from "../tables/CollectionLoadingState.vue";
import {computed,ref} from 'vue';
import {AcornBadge,AcornButton,AcornCollection,AcornDataTable,AcornEmptyState,AcornInlineAlert,AcornModelChip,AcornStack,AcornSwitch,AcornTooltip} from '@esconsulting-io/acorn-ui-vue';
import type {AcornDataTableInstance,CollectionActionRequestDetail,CollectionValue,DataTableColumn,DataTableSort,DataTableValue} from '@esconsulting-io/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import TableRecordIdentity from '../tables/TableRecordIdentity.vue';
import AppIcon from '../AppIcon.vue';
import type {GuardrailScopeStatus} from '../../lib/guardrail-scope';
import {withModelLabels} from '../../lib/model-display';
import {toolsActiveElement} from '../../lib/tools-focus';
import type {GuardrailModel,GuardrailRecord,GuardrailsHost,GuardrailOperationState} from '../../lib/guardrails';
const props=defineProps<{records:GuardrailRecord[];models:GuardrailModel[];state:'loading'|'ready'|'error';host:GuardrailsHost|null;selectedId?:string|null;scope?:boolean;operations?:Record<string,GuardrailOperationState>;mutationsReady?:boolean;statuses?:Record<string,GuardrailScopeStatus>;scopeError?:string}>();
const emit=defineEmits<{retry:[];select:[record:GuardrailRecord,source:HTMLElement];create:[source:HTMLElement];toggle:[record:GuardrailRecord,enabled:boolean];check:[id:string];resetScope:[record:GuardrailRecord]}>();
const query=ref(''),sort=ref<DataTableSort|null>(null);
const GuardrailsDataTable=AcornDataTable as new()=>AcornDataTableInstance<GuardrailRecord>;
const modelsById = computed(() => new Map(props.models.map(model => [model.id, model])));
const modelNames = computed(() => {
 const ids = new Set(props.records.flatMap(row => row.model?.trim() ? [row.model] : []));
 const models = withModelLabels([...ids].map(model => ({
  model, provider: modelsById.value.get(model)?.provider, label: modelsById.value.get(model)?.label,
 })));
 return new Map(models.map(({model,label}) => [model,label]));
});
const modelLabel = (row: GuardrailRecord) => modelNames.value.get(row.model ?? '') ?? '';
const rows = computed(() => {
 const text = query.value.trim().toLowerCase();
 const values = props.records.filter(row => !text || [row.label, row.description, row.model, row.id, modelLabel(row)]
  .some(value => value?.toLowerCase().includes(text)));
 if (sort.value) {
  const { columnId, direction } = sort.value;
  const label = columnId === 'label' ? (row: GuardrailRecord) => row.label : modelLabel;
  values.sort((a, b) => label(a).localeCompare(label(b)) * (direction === 'asc' ? 1 : -1));
 }
 return values;
});
const columns = computed<DataTableColumn<GuardrailRecord>[]>(() => {
 const names = modelNames.value;
 return [
  {id:'label',label:'Guardrail',value:r=>r.label,identity:true,sortable:true,minWidth:'14rem',responsivePriority:'primary'},
  {id:'model',label:'Model',value:row=>names.get(row.model ?? '')??'—',sortable:true,minWidth:'9rem',responsivePriority:'secondary'},
  {id:'enabled',label:props.scope?'Available':'Enabled',value:r=>props.scope?r.available:r.enabled,minWidth:props.scope?'15rem':'7rem',width:'1%',responsivePriority:'primary'},
  {id:'evaluator',label:'Evaluator',value:r=>r.evaluator_type==='llm'?'LLM':'Deterministic',width:'1%',minWidth:'7rem',responsivePriority:'secondary'},
 ];
});
const collection=computed<CollectionValue>(()=>({title:'Guardrails',headingLevel:2,...(!props.scope?{primaryAction:{id:'create-guardrail',label:'Create Guardrail',disabled:props.state!=='ready'||props.host?.canManageTenant!==true||!props.host.update}}:{}),search:{label:'Search guardrails',query:query.value}}));
const table=computed<DataTableValue<GuardrailRecord>>(()=>({label:'Guardrails', identitySize: 'compact',rows:rows.value,rowKey:r=>r.id,columns:columns.value,sort:sort.value,result:props.state==='loading'?{status:'loading',message:'Loading guardrails…'}:props.state==='error'?{status:'error',message:props.scope?'Couldn’t load scoped guardrails.':'Couldn’t load guardrails.'}:{status:'ready'},emptyMessage:query.value.trim()?'No matching guardrails found':'No guardrails available',captionVisibility: 'visually-hidden',responsive:'priority',rowActivation:true,rowDividers:'header-only'}));
function displayedAvailability(row: GuardrailRecord) {
 return props.operations?.[row.id]?.availabilityIntent ?? (props.scope ? row.available : row.enabled);
}
function toggle(event: Event, row: GuardrailRecord) {
 const input = event.target as HTMLInputElement;
 emit('toggle', row, input.checked);
 input.checked = displayedAvailability(row);
}
function focusCollection(){const input=document.querySelector<HTMLInputElement>('input[aria-label="Search guardrails"]');input?.focus({preventScroll:true});}
function collectionAction(event:CustomEvent<CollectionActionRequestDetail>){
 if(event.detail.id!=='create-guardrail')return;
 const source=event.composedPath().find(item=>item instanceof HTMLButtonElement);
 emit('create',source instanceof HTMLElement?source:toolsActiveElement()??document.body);
}
defineExpose({focusCollection});
</script>
<template>
 <AcornCollection :value="collection" @collection-action-request="collectionAction" @collection-query-request="query=$event.detail.query" @collection-clear-request="query=''">
 <GuardrailsDataTable :value="table" @data-table-sort-request="sort=$event.detail" @data-table-retry-request="$emit('retry')">
 <template #header="{column,sort:active,requestSort}"><button v-if="column.sortable" type="button" data-acorn-table-header-action :aria-label="`Sort by ${column.label}`" :disabled="state!=='ready'" @click="requestSort(active?.columnId!==column.id?'asc':active.direction==='asc'?'desc':null)">{{ column.label }}<AppIcon :name="active?.columnId===column.id?active.direction==='asc'?'action.sort-asc':'action.sort-desc':'action.sort'" /></button><span v-else>{{ column.label }}</span></template>
 <template #cell="{row,columnId,value}">
 <TableRecordIdentity v-if="columnId==='label'" :name="row.label" icon="page.guardrails" :description="row.description" :action-label="row.label" :aria-current="selectedId===row.id?'true':undefined" @activate="$emit('select',row,$event.currentTarget as HTMLElement)" />
 <div v-else-if="columnId==='enabled'" class="guardrail-availability-cell"><div class="guardrail-availability-controls">
 <AcornBadge v-if="scope" size="sm" :tone="statuses?.[row.id]?.local?'info':'neutral'" :title="statuses?.[row.id]?.detail">{{ statuses?.[row.id]?.label??'Tenant default' }}</AcornBadge>
 <AcornSwitch size="sm"><input type="checkbox" role="switch" :aria-label="`${scope?'Available':'Enabled'}: ${row.label}`" :checked="displayedAvailability(row)" :disabled="!mutationsReady||host?.canManageTenant!==true||!(scope?host.scopeWrite:host.update)||state!=='ready'||Boolean(scopeError)||['saving','unconfirmed'].includes(operations?.[row.id]?.status??'')" :title="host?.canManageTenant!==true?'Tenant admin permission required to edit.':scopeError?'Reload current availability before changing it.':['saving','unconfirmed'].includes(operations?.[row.id]?.status??'')?'Wait for saved-state confirmation.':undefined" @change="toggle($event,row)"></AcornSwitch>
 <AcornTooltip v-if="scope&&statuses?.[row.id]?.local"><AcornButton variant="secondary" size="sm"><button type="button" :aria-label="`Reset availability override: ${row.label}`" :disabled="host?.canManageTenant!==true||!host.scopeWrite||Boolean(scopeError)||['saving','unconfirmed'].includes(operations?.[row.id]?.status??'')" @click="$emit('resetScope',row)">Reset</button></AcornButton><template #content><span>{{ host?.canManageTenant!==true?'Tenant admin permission required to edit.':!host.scopeWrite?'Updating scoped availability is unavailable.':scopeError?'Reload current availability before changing it.':['saving','unconfirmed'].includes(operations?.[row.id]?.status??'')?'Wait for saved-state confirmation.':'Use inherited availability.' }}</span></template></AcornTooltip></div>
 <AcornText v-if="operations?.[row.id]?.error" size="sm" role="alert"><p>{{ operations[row.id].error }}</p></AcornText><AcornButton v-if="operations?.[row.id]?.status==='unconfirmed'" variant="secondary" size="sm"><button type="button" :aria-label="`Check saved state: ${row.label}`" @click="$emit('check',row.id)">Check saved state</button></AcornButton></div>
 <AcornBadge v-else-if="columnId==='evaluator'" size="sm">{{ value }}</AcornBadge><div v-else-if="columnId==='model'&&row.model?.trim()" class="guardrail-model-cell">
  <AcornModelChip :model="row.model" :label="modelLabel(row)" :provider="modelsById.get(row.model)?.provider" overflow="wrap" presentation="inline" />
 </div>
 <AcornText v-else><span>{{ value }}</span></AcornText>
 </template>
 <template #state="{kind,message,requestRetry}"><AcornStack>
 <CollectionLoadingState v-if="kind==='loading'" :message="message" />
 <AcornInlineAlert v-else-if="kind==='error'" tone="critical" announcement="assertive">
  <div data-acorn-inline-alert-message><p>{{ message }}</p></div>
  <div data-acorn-inline-alert-actions>
   <AcornButton variant="secondary" size="sm"><button type="button" @click="requestRetry()">Retry loading guardrails</button></AcornButton>
  </div>
 </AcornInlineAlert>
 <AcornEmptyState v-else :value="{ heading: message, headingLevel: 3 }" />
 </AcornStack></template>
 </GuardrailsDataTable>
 </AcornCollection>
</template>

<style scoped>.guardrail-availability-cell{display:flex;flex-direction:column;gap:var(--acorn-space-sm)}.guardrail-availability-controls{display:flex;align-items:center;gap:var(--acorn-space-sm);white-space:nowrap}
.guardrail-model-cell{display:grid;justify-items:start;gap:var(--acorn-space-xs);min-inline-size:0}
</style>
