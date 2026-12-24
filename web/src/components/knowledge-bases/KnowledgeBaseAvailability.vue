<script setup lang="ts">
import {computed,nextTick,onBeforeUnmount,ref,shallowRef,watch} from 'vue';
import {AcornBox,AcornButton,AcornConfirmationDialog,AcornInformationList,AcornStack} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import LoadingStatus from '../LoadingStatus.vue';
import {KbAvailabilitySessionError,type KbAvailabilityRepository,type KbAvailabilitySnapshot} from '../../lib/kb-availability';
import type {KbAvailabilityActivity} from '../../lib/kb-availability-activity';
const props=defineProps<{id:string;repository:KbAvailabilityRepository;activity:KbAvailabilityActivity;contextKey:string;targetLabel:string;busy?:boolean}>();
const record=shallowRef<KbAvailabilitySnapshot|null>(null),phase=ref<'loading'|'ready'|'error'>('loading'),heading=ref<HTMLElement|null>(null),returnFocus=shallowRef<HTMLElement|null>(null),selection=shallowRef<{before:KbAvailabilitySnapshot;available:boolean;repository:KbAvailabilityRepository;contextKey:string}|null>(null);let alive=true,request:AbortController|null=null;
const entry=computed(()=>props.activity.entries.value.find(entry=>entry.contextKey===props.contextKey&&entry.id===props.id));
const label=computed(()=>selection.value?.available?'Make available':'Make unavailable');
async function load(){
 if(!alive||props.activity.retired.value)return;request?.abort();const current=request=new AbortController(),repository=props.repository,id=props.id;phase.value='loading';
 try{if(entry.value){if(entry.value.phase!=='pending')await props.activity.check(entry.value.key,repository,props.contextKey);if(!alive||current!==request||current.signal.aborted||props.activity.retired.value)return;record.value=entry.value.current??entry.value.before;}
  else{const value=await repository.read(id,current.signal);if(!alive||current!==request||current.signal.aborted)return;if(!props.activity.observe(value.owner)){record.value=null;return;}record.value=value;}phase.value='ready';
 }catch(error){if(!alive||current!==request||current.signal.aborted)return;if(error instanceof KbAvailabilitySessionError){props.activity.retire();record.value=null;return;}phase.value='error';}
 finally{if(request===current)request=null;}
}
function ask(event:Event){if(props.busy||!record.value?.canChange||phase.value!=='ready'||props.activity.blocked(props.contextKey,props.id))return;returnFocus.value=event.currentTarget instanceof HTMLElement?event.currentTarget:heading.value;selection.value={before:structuredClone(record.value),available:!record.value.available,repository:props.repository,contextKey:props.contextKey};}
async function decide(confirm:boolean){const captured=selection.value;if(confirm)returnFocus.value=heading.value;selection.value=null;if(!confirm||!captured||!alive||props.busy||captured.repository!==props.repository||captured.contextKey!==props.contextKey)return;await props.activity.run(props.contextKey,props.targetLabel,props.repository,captured.before,captured.available);await nextTick();if(alive&&document.activeElement===document.body)heading.value?.focus({preventScroll:true});}
async function check(){if(entry.value)await props.activity.check(entry.value.key,props.repository,props.contextKey);}
async function adopt(){if(entry.value)await props.activity.adopt(entry.value.key,props.repository,props.contextKey);await nextTick();if(alive&&document.activeElement===document.body)heading.value?.focus({preventScroll:true});}
watch(()=>entry.value?.current,value=>{if(value)record.value=value;});
watch(()=>props.activity.retired.value,ended=>{if(ended){request?.abort();record.value=null;selection.value=null;returnFocus.value=null;}},{flush:'sync'});
watch([()=>props.repository,()=>props.id,()=>props.contextKey],()=>{record.value=null;selection.value=null;void load();},{immediate:true});
onBeforeUnmount(()=>{alive=false;request?.abort();selection.value=null;returnFocus.value=null;});
</script>
<template>
 <section aria-label="Knowledge base availability"><AcornStack>
  <AcornHeading size="sm"><h3 ref="heading" tabindex="-1">Catalog availability</h3></AcornHeading>
  <AcornText size="sm"><p>Availability controls assignment and use in runs. Content and existing assignments are retained; availability does not confirm indexed content.</p></AcornText>
  <AcornText v-if="activity.retired.value"><p>Reopen the workspace to load availability.</p></AcornText>
  <LoadingStatus v-else-if="phase==='loading'" message="Loading availability…" />
  <AcornText v-else-if="phase==='error'" role="alert"><p>Couldn’t load current availability and authority. {{record?'Previously observed state is retained.':'Refresh availability to try again.'}}</p></AcornText>
  <template v-if="record&&!activity.retired.value">
   <AcornInformationList><dl><div><dt>Last checked availability</dt><dd>{{record.available?'Available':'Unavailable'}}</dd></div><div v-if="record.agents.length"><dt>Visible assigned agents</dt><dd><span v-for="(agent,index) in record.agents" :key="agent.id">{{index?', ':''}}{{agent.name}}</span></dd></div></dl></AcornInformationList>
   <AcornText v-if="!record.canChange" size="sm"><p>A tenant administrator in the owning context must have current edit authority to change availability.</p></AcornText>
   <AcornText v-if="entry" :role="['uncertain','conflict','forbidden','rejected'].includes(entry.phase)?'alert':'status'"><p>{{entry.message}}</p></AcornText><AcornText v-if="entry?.readbackError" role="alert"><p>{{entry.readbackError}}</p></AcornText>
  </template>
  <div v-if="!activity.retired.value" class="kb-availability-actions">
   <AcornButton variant="secondary" size="sm"><button type="button" :disabled="phase==='loading'||entry?.phase==='pending'||entry?.checking" @click="load()">Refresh availability</button></AcornButton>
   <AcornButton v-if="record?.canChange" :variant="record.available?'destructive':'secondary'" size="sm"><button type="button" :disabled="busy||phase!=='ready'||activity.blocked(contextKey,id)" @click="ask">{{record.available?'Make unavailable':'Make available'}}</button></AcornButton>
   <AcornButton v-if="entry&&entry.phase!=='pending'" variant="secondary" size="sm" :loading="entry.checking"><button type="button" :disabled="entry.checking" @click="check">Check current state</button></AcornButton>
   <AcornButton v-if="entry?.current&&['uncertain','conflict','forbidden'].includes(entry.phase)" variant="secondary" size="sm"><button type="button" :disabled="entry.checking" @click="adopt">Use current state</button></AcornButton>
  </div>
 </AcornStack></section>
 <Teleport to="body"><AcornConfirmationDialog :open="selection!==null" :final-focus-element="returnFocus" @confirmation-action="decide($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>{{label}}</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText><p data-acorn-confirmation-dialog-message>{{selection?`${label} for ${selection.before.name} in ${targetLabel}? Content and existing assignments are retained.`:'Review this availability change.'}}</p></AcornText></AcornBox></div><footer class="kb-availability-actions"><AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel>Keep current availability</button></AcornButton><AcornButton :variant="selection?.available?'primary':'destructive'"><button type="button" data-acorn-confirmation-dialog-confirm>{{label}}</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport>
</template>
<style scoped>.kb-availability-actions { display:flex; flex-wrap:wrap; gap:var(--acorn-space-sm); }</style>
