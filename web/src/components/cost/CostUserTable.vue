<script setup lang="ts">
import {computed,nextTick,ref,watch} from 'vue';
import {AcornButton,AcornDataTable,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import type {AcornDataTableInstance,DataTableColumn,DataTableSort,DataTableValue} from '@esconsulting-io/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import ReportEmptyState from '../reports/ReportEmptyState.vue';
import {costMoney,costCount} from '../../lib/cost';
import type {CostHost,CostPresentation,CostRepository} from '../../lib/cost';
import {sortedCostRows,type CostUserRow} from '../../lib/cost-breakdown';
import {canEditCostUser,type CostUserOperation} from '../../lib/cost-user-budget';
import CostUserBudget from './CostUserBudget.vue';
import TableRecordIdentity from '../tables/TableRecordIdentity.vue';
import TableRowActions, { type TableRowAction } from '../tables/TableRowActions.vue';
const props=defineProps<{rows:CostUserRow[];kind:'usage'|'budget';presentation:CostPresentation;canInspect:boolean;emptyMessage:string;host:CostHost;repository:CostRepository;operationFor:(id:string)=>CostUserOperation;prepareUser:(id:string)=>void;fallbackFocus:HTMLElement|null}>();
const emit=defineEmits<{inspect:[row:CostUserRow,button:HTMLButtonElement];'edit-user':[row:CostUserRow,button:HTMLButtonElement];'save-user':[id:string,value:number|null];'check-user':[id:string]}>();
const inline=ref(new Set<string>()),buttons=new Map<string,HTMLButtonElement>(),root=ref<HTMLElement|null>(null);
function edit(row:CostUserRow,button:HTMLButtonElement){if(!canEditCostUser(props.host,row)||!row.userId)return;buttons.set(row.key,button);props.prepareUser(row.userId);if(props.presentation==='package')emit('edit-user',row,button);else inline.value=new Set([...inline.value,row.userId]);}
async function closeInline(row:CostUserRow,restore:boolean){inline.value=new Set([...inline.value].filter(id=>id!==row.userId));await nextTick();if(restore){const target=buttons.get(row.key);if(target?.isConnected)target.focus();else if(props.fallbackFocus?.isConnected)props.fallbackFocus.focus();else root.value?.focus();}}
function capReason(row:CostUserRow):string|null{
 if(!row.userId)return 'No user is associated with this usage.';
 if(!props.host.capabilities.includes('setUserCap')||props.host.presentation==='scoped'&&props.host.pooledBudgets)return 'User cap editing is not supported in this workspace.';
 if(props.host.canManageTenant!==true||props.host.canManageBudget===false)return 'Administrator access is required to edit user caps.';
 if(!canEditCostUser(props.host,row))return 'This user’s monthly cap is read-only.';
 if(inline.value.has(row.userId))return 'The monthly cap editor is already open.';
 return null;
}
function rowActions(row:CostUserRow):TableRowAction[]{const reason=capReason(row);return [{id:'edit-cap',label:'Edit cap',icon:'action.edit',accessibleLabel:`Edit monthly cap for ${row.userId??row.user}`,disabled:Boolean(reason),reason}];}
const UserDataTable=AcornDataTable as new()=>AcornDataTableInstance<CostUserRow>;
const sort=ref<DataTableSort|null>(null),page=ref(1);
const columns=computed<DataTableColumn<CostUserRow>[]>(()=>{
 const user:DataTableColumn<CostUserRow>={id:'user',label:'User',value:row=>row.user,identity:true,minWidth:'8rem',sortable:true};
 if(props.kind==='usage')return [
  user,
  {id:'cost',label:'Spend',value:row=>row.cost,minWidth:'5.5rem',alignment:'end',sortable:true},
  {id:'requests',label:'Requests',value:row=>row.requests,minWidth:'6rem',alignment:'end',sortable:true},
 ];
 return [
  user,
  {id:'cap',label:'Cap',value:row=>row.cap,minWidth:'5rem',alignment:'end',sortable:true},
  {id:'remaining',label:'Remaining',value:row=>row.remaining,minWidth:'6.5rem',alignment:'end',sortable:true},
  ...(props.presentation==='scoped' ? [{id:'percent',label:'Cap used',value:(row:CostUserRow)=>row.percent,minWidth:'7rem',alignment:'end' as const,sortable:true}] : []),
  // eslint-disable-next-line acorn/no-actions-column-header -- DataTable requires a label and actions:true visually hides it; table-guidance verifies the rendered header.
  {id:'actions',label:'Actions',value:()=>'',actions:true,width:'1%',alignment:'end'},
 ];
});
const ordered=computed(()=>sortedCostRows(props.rows,sort.value,(row,id)=>columns.value.find(col=>col.id===id)?.value(row)));
const paginated=computed(()=>props.presentation==='scoped'&&props.rows.length>20),pages=computed(()=>Math.max(1,Math.ceil(props.rows.length/20)));
const visible=computed(()=>paginated.value?ordered.value.slice((page.value-1)*20,page.value*20):ordered.value);
const table=computed<DataTableValue<CostUserRow>>(()=>({label:props.kind==='usage'?'User costs':'User budgets', identitySize: 'compact',captionVisibility: 'visually-hidden',rows:visible.value,rowKey:row=>row.key,columns:columns.value,sort:sort.value,emptyMessage:props.emptyMessage}));
function changeSort(event:CustomEvent<DataTableSort|null>){sort.value=event.detail;page.value=1;}
watch(()=>props.rows,()=>{page.value=Math.min(page.value,pages.value);});
</script>
<template>
 <div ref="root" tabindex="-1"><AcornStack>
  <UserDataTable :data-responsive-table-policy="kind === 'usage' ? 'userCosts' : 'userBudgets'" :value="table" @data-table-sort-request="changeSort">
   <template v-if="kind === 'usage'" #state="{ message }">
    <ReportEmptyState :value="{ heading: message, headingLevel: 3 }" />
   </template>
   <template #cell="{row,columnId,value}">
    <template v-if="columnId==='user'"><TableRecordIdentity :name="row.user" icon="page.about-you" :action-label="canInspect&&row.userId ? `View usage for ${row.userId}` : undefined" @activate="emit('inspect',row,$event.currentTarget as HTMLButtonElement)" /></template>
    <template v-else-if="columnId==='actions'"><TableRowActions :name="row.user" :actions="rowActions(row)" @select="(_action,source)=>edit(row,source)" /></template>
    <template v-else-if="columnId==='cap'"><AcornStack><span data-acorn-table-numeric>{{costMoney(value as number|null)}}</span>
     <section v-if="row.userId&&inline.has(row.userId)" class="cost-user-cap-task" data-responsive-column-required role="region" :aria-label="`Monthly cap for ${row.userId}`"><AcornText v-if="repository.mode==='live'" size="sm" tone="secondary"><p>Tenant: {{host.tenantId}}</p></AcornText><CostUserBudget :open="true" :user-id="row.userId" :repository="repository" :operation="operationFor(row.userId)" :can-edit="canEditCostUser(host,row)" @save="emit('save-user',row.userId!,$event)" @check="emit('check-user',row.userId!)" @close="closeInline(row,$event)"/></section>
     <AcornText v-if="row.userId&&operationFor(row.userId).message.value?.startsWith('User cap saved.')" size="sm" role="status"><span>User cap saved.</span></AcornText>
    </AcornStack></template>
    <span v-else data-acorn-table-numeric>{{columnId==='requests'?costCount(value as number):columnId==='percent'?(value==null?'—':`${Number(value).toFixed(2)}%`):costMoney(value as number|null)}}</span>
   </template>
  </UserDataTable>
  <div v-if="paginated" class="cost-pagination" role="group" :aria-label="kind === 'usage' ? 'User cost pages' : 'User budget pages'">
   <AcornText size="sm"><p>{{(page-1)*20+1}}–{{Math.min(page*20,rows.length)}} of {{rows.length}} · Page {{page}} of {{pages}}</p></AcornText>
   <AcornButton v-for="item in [{label:'First page',target:1},{label:'Previous page',target:page-1},{label:'Next page',target:page+1},{label:'Last page',target:pages}]" :key="item.label" variant="secondary" size="sm"><button type="button" :disabled="item.label==='First page'||item.label==='Previous page'?page===1:page===pages" @click="page=item.target">{{item.label}}</button></AcornButton>
  </div>
 </AcornStack></div>
</template>
