<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import { holdStartupWhile } from "../../composables/startup-readiness";
import {computed,nextTick,onBeforeUnmount,onMounted,ref} from 'vue';
import {AcornBox,AcornButton,AcornConfirmationDialog,AcornForm,AcornHeading,AcornStack,AcornSwitch,AcornText} from '@esconsulting-io/acorn-ui-vue';
import {createMemoryCapability,type MemoryCapabilityRepository} from '../../lib/memory-capability';
const props=defineProps<{repository:MemoryCapabilityRepository;externalBusy?:boolean}>(),revision=ref(0),controller=createMemoryCapability(props.repository,()=>revision.value++);
const state=computed(()=>{void revision.value;return{...controller.state};}),blocked=computed(()=>{void revision.value;return controller.blocked;});
const control=ref<HTMLInputElement|null>(null),signoutOpen=ref(false);let decide:((accepted:boolean)=>void)|undefined;
function change(event:Event){const input=event.target as HTMLInputElement,value=input.checked;input.checked=state.value.enabled===true;if(!props.externalBusy)void controller.change(value);}
async function read(){const focus=document.activeElement;await controller.read();await nextTick();if(focus&&!focus.isConnected&&state.value.phase==='ready')control.value?.focus({preventScroll:true});}
function resolve(accepted:boolean){signoutOpen.value=false;decide?.(accepted);decide=undefined;}
async function requestWorkspaceLeave(action:()=>void|Promise<void>,signOut=false){if(blocked.value){if(!signOut)return false;signoutOpen.value=true;if(!await new Promise<boolean>(r=>decide=r))return false;controller.retire();}await action();return true;}
function beforeUnload(event:BeforeUnloadEvent){if(blocked.value){event.preventDefault();event.returnValue='';}}
function focus(){if(state.value.phase==='ready'&&!blocked.value&&!props.externalBusy)void read();}
onMounted(()=>{void read();window.addEventListener('beforeunload',beforeUnload);window.addEventListener('focus',focus);});
onBeforeUnmount(()=>{window.removeEventListener('beforeunload',beforeUnload);window.removeEventListener('focus',focus);controller.retire();resolve(false);});
defineExpose({requestWorkspaceLeave,contextBlocked:blocked,requiresLeaveGuard:blocked,retire:controller.retire,retirementMessage:computed(()=>state.value.phase==='retired'?state.value.message:'')});
holdStartupWhile(() => state.value.phase === "loading");
</script>
<template>
 <section aria-label="Memory use setting"><AcornStack>
  <AcornText size="sm" tone="secondary"><p>Your memory setting applies across scopes in this tenant.</p></AcornText>
  <LoadingStatus v-if="state.phase==='loading'" message="Loading your memory setting…" />
  <AcornForm v-if="state.enabled!==null" layout="vertical" control-size="md"><form @submit.prevent>
   <AcornSwitch><input id="memory-capability" ref="control" type="checkbox" role="switch" :checked="state.enabled" :disabled="state.phase!=='ready'||state.reading||externalBusy" aria-describedby="memory-capability-help" @change="change" /><label for="memory-capability">Use saved memory</label></AcornSwitch>
   <AcornText size="sm" tone="secondary"><p id="memory-capability-help">Allow agents to use saved memory. Turning this off keeps saved entries.</p></AcornText>
  </form></AcornForm>
  <AcornText v-if="state.phase==='saving'||state.reading&&state.phase!=='loading'" role="status"><p>{{state.phase==='saving'?'Saving memory setting…':'Checking current saved setting…'}}</p></AcornText>
  <AcornText v-if="state.message" role="alert"><p>{{state.message}}</p></AcornText>
  <AcornButton v-if="['error','conflict','uncertain'].includes(state.phase)" variant="secondary"><button type="button" :disabled="state.reading" @click="read">{{state.phase==='uncertain'?'Check saved state':state.enabled===null?'Retry loading':'Reload current setting'}}</button></AcornButton>
 </AcornStack></section>
 <Teleport to="body"><AcornConfirmationDialog :open="signoutOpen" @confirmation-action="resolve($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Sign out</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText><p data-acorn-confirmation-dialog-message>A save already sent may still finish. Check your memory setting when you return.</p></AcornText></AcornBox></div><footer><AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel>Stay signed in</button></AcornButton><AcornButton variant="primary"><button type="button" data-acorn-confirmation-dialog-confirm>Sign out</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport>
</template>
