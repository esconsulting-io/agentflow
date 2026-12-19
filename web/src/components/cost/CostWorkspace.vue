<script setup lang="ts">
import {computed,nextTick,onBeforeUnmount,watch} from 'vue';
import type {CostHost,CostRepository} from '../../lib/cost';
import {createCostRead} from '../../lib/cost-requests';
import {costAuthorityKey} from '../../lib/cost-operations';
import {retryRead} from '../../lib/read-recovery';
import CostOwner from './CostOwner.vue';
const props=defineProps<{repository:CostRepository}>();
const host=createCostRead<CostHost>();
const ownerKey=computed(()=>JSON.stringify([props.repository.key,host.data.value?costAuthorityKey(host.data.value):'pending']));
const ownerRepository=computed(()=>host.data.value&&host.data.value.state==='ready'&&host.data.value.canManageTenant===true?props.repository.forHost?.(host.data.value)??props.repository:props.repository);
let attached=true,revalidateRequest:AbortController|null=null;
function shouldRestoreFocus(){const focused=document.activeElement;return focused instanceof Element&&Boolean(focused.closest('.cost-workspace,.cost-user-dialog,.cost-user-budget-dialog'));}
async function acceptHost(next:CostHost,restoreFocus=false){host.accept(next);if(restoreFocus&&(!next.enabled||next.state!=='ready'||next.canManageTenant!==true)){const accepted=ownerKey.value;await nextTick();if(attached&&ownerKey.value===accepted&&document.activeElement===document.body)document.getElementById('agents-page-heading')?.focus({preventScroll:true});}}
async function load(force=false){revalidateRequest?.abort();revalidateRequest=null;await host.load(signal=>!force&&props.repository.hostInitial?props.repository.hostInitial(signal):props.repository.host(signal));}
async function revalidateHost(repository:CostRepository){
 revalidateRequest?.abort();
 const controller=revalidateRequest=new AbortController();
 try{
  const next=await retryRead(signal=>repository.host(signal),controller.signal);
  if(!attached||controller!==revalidateRequest||controller.signal.aborted||props.repository!==repository)return;
  const previous=host.data.value;
  if(!previous||costAuthorityKey(previous)!==costAuthorityKey(next)||previous.state!==next.state||previous.canManageTenant!==next.canManageTenant||previous.canManageBudget!==next.canManageBudget||previous.enabled!==next.enabled||JSON.stringify([...previous.capabilities].sort())!==JSON.stringify([...next.capabilities].sort())){
   await acceptHost(next,shouldRestoreFocus());
  }
 }catch{
  if(!attached||controller!==revalidateRequest||controller.signal.aborted||props.repository!==repository)return;
  if(host.data.value)await acceptHost({...host.data.value,state:'verification-error',canManageTenant:null,canManageBudget:false,capabilities:[]},shouldRestoreFocus());
 }
}
watch(ownerKey, async () => {
  if (document.activeElement?.id !== 'agents-page-heading') return;
  const accepted = ownerKey.value;
  await nextTick();
  if (attached && ownerKey.value === accepted && document.activeElement === document.body) {
    document.getElementById('agents-page-heading')?.focus({ preventScroll: true });
  }
});
watch(()=>props.repository,(repository,_previous,onCleanup)=>{
 const stop=repository.subscribeHost?.(next=>{if(attached&&props.repository===repository)void acceptHost(next,shouldRestoreFocus());});
 onCleanup(()=>stop?.());
 const cached=repository.cachedHost?.()??null;
 if(cached){
  host.accept(cached);
  void revalidateHost(repository);
 }else{
  void load();
 }
},{immediate:true});
onBeforeUnmount(()=>{attached=false;revalidateRequest?.abort();revalidateRequest=null;host.abort();});
</script>
<template>
  <CostOwner :key="ownerKey" :owner-key="ownerKey" :repository="ownerRepository" :host="host.data.value"
    :host-status="host.status.value" :host-error="host.error.value" @retry-host="load(true)" @host-update="acceptHost">
    <template #child-report="report"><slot name="child-report" v-bind="report" /></template>
  </CostOwner>
</template>
