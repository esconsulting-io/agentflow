<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import {computed,nextTick,onBeforeUnmount,ref,watch} from 'vue';
import { AcornTooltip, AcornButton,AcornForm,AcornFormField,AcornInlineAlert,AcornInput,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import type {CostRepository} from '../../lib/cost';
import {costExactMoney,parseCostCap} from '../../lib/cost-budget';
import type {CostUserOperation} from '../../lib/cost-user-budget';
const props=defineProps<{open:boolean;userId:string;repository:CostRepository;operation:CostUserOperation;canEdit:boolean}>();
const emit=defineEmits<{save:[value:number|null];check:[];close:[restoreFocus:boolean]}>();
const root=ref<HTMLElement|null>(null),input=ref<HTMLInputElement|null>(null),draft=ref(''),validation=ref<string|null>(null);
const reloadButton=ref<HTMLButtonElement|null>(null),cancelButton=ref<HTMLButtonElement|null>(null);
const busy=computed(()=>['writing','confirming'].includes(props.operation.mutation.phase.value));
const unresolved=computed(()=>['unknown','conflict'].includes(props.operation.mutation.phase.value));
const explicitKnown=computed(()=>props.operation.current.data.value?.explicit_cap_known!==false);
const writable=computed(()=>props.canEdit&&explicitKnown.value&&props.operation.current.status.value==='ready'&&(!Object.hasOwn(props.operation.current.data.value!,'can_update')||props.operation.current.data.value!.can_update===true));
function ownsFocus(){return document.activeElement===document.body||Boolean(root.value?.contains(document.activeElement));}
function cancel(){if(!busy.value)emit('close',ownsFocus());}
async function load(fromAction=false){const before=document.activeElement,returnFromAction=fromAction===true&&Boolean(root.value?.contains(before));await props.operation.current.load(signal=>props.repository.userBudget(props.userId,signal));if(!props.open)return;const saved=props.operation.current.data.value;if(saved){draft.value=saved.explicit_cap_known===false||saved.monthly_budget_usd===null?'':String(saved.monthly_budget_usd);validation.value=null;await nextTick();const current=document.activeElement,nativeDefault=current===document.body||current===input.value||!fromAction&&current===root.value?.closest('[data-acorn-dialog-content]')?.querySelector('[data-acorn-dialog-close]');if(nativeDefault||returnFromAction&&(current===before||current===document.body))(writable.value?input.value:reloadButton.value)?.focus();}}
function submit(){if(!writable.value||busy.value||unresolved.value)return;const parsed=parseCostCap(draft.value);if(!parsed.ok){validation.value=parsed.message;input.value?.focus();return;}validation.value=null;if(parsed.value===props.operation.current.data.value?.monthly_budget_usd){emit('close',ownsFocus());return;}emit('save',parsed.value);}
watch(()=>[props.open,props.userId],()=>{props.operation.current.abort();if(props.open)void load();},{immediate:true});
watch(()=>props.operation.message.value,message=>{if(props.open&&message?.startsWith('User cap saved.'))emit('close',ownsFocus());});
onBeforeUnmount(()=>props.operation.current.abort());
</script>
<template>
 <div ref="root" class="cost-user-cap-task"><AcornStack>
  <LoadingStatus v-if="operation.current.status.value==='loading'" message="Loading saved user cap…" />
  <template v-else-if="operation.current.status.value==='error'"><AcornInlineAlert tone="critical" announcement="assertive" actions-layout="inline"><div data-acorn-inline-alert-message><AcornText size="sm"><p>Saved user cap unavailable. {{operation.current.error.value}}</p></AcornText></div><div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button ref="reloadButton" type="button" @click="load(true)">Retry saved user cap</button></AcornButton></div></AcornInlineAlert></template>
  <template v-else-if="operation.current.data.value">
   <AcornText size="sm"><p>{{unresolved?'Last confirmed effective cap:':'Effective cap:'}} {{costExactMoney(operation.current.data.value.user_cap_usd,operation.current.data.value.user_cap_usd_exact)}} · {{!explicitKnown?'Current override could not be verified.':operation.current.data.value.monthly_budget_usd===null?'Inherited / default':'Explicit override'}}</p></AcornText>
   <AcornButton v-if="!explicitKnown&&!unresolved" variant="secondary" size="sm"><button ref="reloadButton" type="button" :disabled="busy" @click="load(true)">Reload saved user cap</button></AcornButton>
   <AcornText v-if="Number(operation.current.data.value.user_cap_usd.toFixed(2))!==operation.current.data.value.user_cap_usd" size="sm"><p>Exact effective cap: {{operation.current.data.value.user_cap_usd_exact}} USD</p></AcornText>

   <AcornText v-if="operation.mutation.phase.value==='rejected'" size="sm" role="alert"><p>{{operation.mutation.error.value}}</p></AcornText>
   <template v-if="unresolved"><AcornText size="sm" role="alert"><p>We couldn’t confirm the cap change. Check the saved user cap before editing again.</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" :disabled="busy" @click="emit('check')">Check saved user cap</button></AcornButton></template>
   <AcornText v-if="operation.message.value&&!operation.message.value.startsWith('User cap saved.')" size="sm" role="status"><p>{{operation.message.value}}</p></AcornText>
   <AcornText v-if="busy" size="sm" role="status"><p>{{operation.mutation.phase.value==='writing'?'Saving user cap…':'Checking saved user cap…'}}</p></AcornText>
   <AcornForm layout="vertical" control-size="sm"><form @submit.prevent="submit"><AcornStack>
    <AcornInput><AcornFormField :label="`Monthly cap for ${userId} in USD`" help-text="Leave blank to use the default cap for this user." :error-message="validation||''"><input ref="input" v-model="draft" type="text" inputmode="decimal" placeholder="e.g. 100.00" :aria-invalid="validation?'true':undefined" :disabled="!writable||busy||unresolved" @input="validation=null"></AcornFormField></AcornInput>
    <div class="cost-budget-actions"><AcornButton variant="secondary" size="sm"><button ref="cancelButton" type="button" :disabled="busy" @click="cancel">Cancel</button></AcornButton><AcornTooltip><AcornButton variant="primary" size="sm" :loading="busy"><button type="submit" :disabled="Boolean((!writable||busy||unresolved) && !(!writable ? 'This user cap is read-only.' : ''))" :aria-disabled="(!writable||busy||unresolved) && (!writable ? 'This user cap is read-only.' : '') ? 'true' : undefined">Save user cap</button></AcornButton><template #content><span>{{ (!writable||busy||unresolved) ? (!writable ? 'This user cap is read-only.' : '') : '' }}</span></template></AcornTooltip></div>
   </AcornStack></form></AcornForm>
  </template>
  <AcornButton v-if="operation.current.status.value==='loading'||operation.current.status.value==='error'" variant="secondary" size="sm"><button type="button" :disabled="busy" @click="cancel">Cancel</button></AcornButton>
 </AcornStack></div>
</template>
