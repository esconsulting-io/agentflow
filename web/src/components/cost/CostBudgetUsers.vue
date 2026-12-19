<script setup lang="ts">
import {computed,ref} from 'vue';
import {AcornBox,AcornButton,AcornContentSection,AcornDialog,AcornInlineAlert,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import LoadingStatus from '../LoadingStatus.vue';
import type {CostHost,CostRepository} from '../../lib/cost';
import type {CostReadStatus} from '../../lib/cost-requests';
import type {CostUserRow} from '../../lib/cost-breakdown';
import CostUserTable from './CostUserTable.vue';
import CostUserBudget from './CostUserBudget.vue';
import AppIcon from '../AppIcon.vue';
import {canEditCostUser,type CostUserOperation} from '../../lib/cost-user-budget';
const props=defineProps<{host:CostHost;show:boolean;rows:CostUserRow[];status:CostReadStatus;enforcementStatus:CostReadStatus;repository:CostRepository;operationFor:(id:string)=>CostUserOperation;prepareUser:(id:string)=>void}>();
const emit=defineEmits<{'retry-user-budgets':[];'retry-enforcement':[];'save-user':[id:string,value:number|null];'check-user':[id:string]}>();
const heading=ref<HTMLHeadingElement|null>(null);
const selected=ref<{row:CostUserRow;button:HTMLButtonElement}|null>(null),open=ref(false);
const row=computed(()=>props.rows.find(item=>item.userId===selected.value?.row.userId)??selected.value?.row??null);
const operation=computed(()=>selected.value?.row.userId?props.operationFor(selected.value.row.userId):null);
const busy=computed(()=>Boolean(operation.value&&['writing','confirming'].includes(operation.value.mutation.phase.value)));
const finalFocus=computed(()=>{const current=props.rows.find(item=>item.userId===selected.value?.row.userId);return current&&canEditCostUser(props.host,current)&&selected.value?.button.isConnected?selected.value.button:heading.value;});
function editUser(item:CostUserRow,button:HTMLButtonElement){if(canEditCostUser(props.host,item)){selected.value={row:item,button};open.value=true;}}
function close(){if(!busy.value)open.value=false;}
</script>
<template>
 <AcornContentSection v-if="show" body-surface="framed" role="region" aria-label="Current month’s budgets by user" :aria-busy="status==='loading'"><AcornBox><AcornStack>
  <AcornHeading size="sm"><h2 ref="heading" tabindex="-1">Current month’s budgets by user</h2></AcornHeading>
  <LoadingStatus v-if="status==='loading'&&!rows.length" message="Loading monthly user budgets…" />
  <AcornInlineAlert v-else-if="status==='error'" tone="critical" announcement="assertive" actions-layout="inline">
   <div data-acorn-inline-alert-message><AcornText size="sm"><p>Couldn’t load monthly user budgets.</p></AcornText></div>
   <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('retry-user-budgets')">Retry monthly user budgets</button></AcornButton></div>
  </AcornInlineAlert>
  <AcornText v-else-if="status==='unavailable'" size="sm"><p>Monthly user budgets are unavailable in this workspace.</p></AcornText>
  <AcornInlineAlert v-if="host.presentation==='package'&&enforcementStatus==='error'" tone="warning" announcement="assertive" actions-layout="inline">
   <div data-acorn-inline-alert-message><AcornText size="sm"><p>Couldn’t load budget enforcement details.</p></AcornText></div>
   <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('retry-enforcement')">Retry budget enforcement details</button></AcornButton></div>
  </AcornInlineAlert>
  <AcornText v-else-if="host.presentation==='package'&&enforcementStatus==='unavailable'" size="sm"><p>Budget enforcement details are unavailable in this workspace.</p></AcornText>
  <CostUserTable v-if="status==='ready'||rows.length" kind="budget" :rows="rows" :presentation="host.presentation" :can-inspect="false" empty-message="No user budgets to show" :host="host" :repository="repository" :operation-for="operationFor" :prepare-user="prepareUser" :fallback-focus="heading" @edit-user="editUser" @save-user="(id,value)=>emit('save-user',id,value)" @check-user="emit('check-user',$event)" />
 </AcornStack></AcornBox></AcornContentSection>
 <Teleport to="body"><AcornDialog v-if="selected&&operation" :open="open" controlled :close-on-outside-pointer="true" :final-focus-element="finalFocus" @dialog-open-change="!$event.detail.open&&close()"><section data-acorn-dialog-content class="cost-user-budget-dialog">
  <header><AcornHeading size="sm"><h2 data-acorn-dialog-title>Monthly cap for {{selected.row.userId}}</h2></AcornHeading><AcornButton variant="ghost" size="sm"><button type="button" data-acorn-dialog-close aria-label="Close user cap editor" :disabled="busy" @click="close"><AppIcon name="action.close" data-acorn-button-icon="start" /></button></AcornButton></header>
  <div data-acorn-dialog-body><AcornBox><AcornStack><AcornText v-if="repository.mode==='live'" size="sm" tone="secondary"><p>Tenant: {{host.tenantId}}</p></AcornText><CostUserBudget :open="open" :user-id="selected.row.userId!" :repository="repository" :operation="operation" :can-edit="canEditCostUser(host,row)" @save="emit('save-user',selected!.row.userId!,$event)" @check="emit('check-user',selected!.row.userId!)" @close="close" /></AcornStack></AcornBox></div>
 </section></AcornDialog></Teleport>
</template>
