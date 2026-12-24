<script setup lang="ts">
import DrawerDeleteMenu from '../DrawerDeleteMenu.vue';
import LoadingStatus from "../LoadingStatus.vue";
import {nextTick,ref,watch} from 'vue';
import {AcornBox,AcornButton,AcornHeading,AcornInformationList,AcornPanel,AcornStack,AcornText} from '@es-agentflow/acorn-ui-vue';
import {memoryDate,type MemoryDetailView,type MemoryDeletionView} from '../../lib/memory-catalog';
const props=defineProps<{view:MemoryDetailView;deletion?:MemoryDeletionView}>(),emit=defineEmits<{close:[];retry:[];remove:[source:HTMLButtonElement];check:[]}>();
const heading=ref<HTMLElement|null>(null),checkButton=ref<HTMLButtonElement|null>(null),deleteMenu=ref<InstanceType<typeof DrawerDeleteMenu>|null>(null),checkingUncertain=ref(false);let returnAfterCheck=false;
function check(){returnAfterCheck=document.activeElement===checkButton.value;checkingUncertain.value=props.deletion?.phase==='uncertain';emit('check');}
watch(()=>props.deletion?.phase,async(phase,previous)=>{if(previous==='checking'&&phase==='idle'){await nextTick();if(returnAfterCheck&&document.activeElement===document.body)(deleteMenu.value?.trigger??heading.value)?.focus({preventScroll:true});returnAfterCheck=false;}else if(previous==='deleting'&&['idle','uncertain','rejected'].includes(phase??'')){await nextTick();if(document.activeElement===document.body||document.activeElement===deleteMenu.value?.trigger)(phase==='idle'?deleteMenu.value?.trigger:checkButton.value)?.focus({preventScroll:true});}},{flush:'post'});
defineExpose({focusHeading(){heading.value?.focus({preventScroll:true});}});
</script>
<template>
 <AcornPanel label="Saved memory" dismiss-action="close" dismiss-label="Close saved memory" @panel-dismiss-request="$emit('close')">
  <AcornHeading slot="header" size="sm"><h2 ref="heading" tabindex="-1">Memory details</h2></AcornHeading>
  <DrawerDeleteMenu v-if="view.record&&deletion?.supported" ref="deleteMenu" slot="actions" label="Delete memory"
   :disabled-reason="deletion.canDelete ? undefined : deletion.message || 'Deleting this memory is unavailable right now.'"
   @select="$emit('remove',$event)" />
  <AcornBox><AcornStack>
   <LoadingStatus v-if="view.state==='loading'" message="Loading saved memory…" />
   <AcornText v-if="view.message" :role="view.state==='error'?'alert':'status'"><p>{{view.message}}</p></AcornText>
   <AcornButton v-if="view.state==='error'" variant="secondary"><button type="button" :disabled="deletion?.blocked" @click="$emit('retry')">Retry loading memory</button></AcornButton>
   <LoadingStatus v-if="deletion?.phase==='deleting'||deletion?.phase==='checking'" :message="deletion.phase==='deleting'?'Deleting saved memory…':'Checking current memory…'" />
   <AcornText v-if="deletion?.message" role="alert"><p>{{deletion.message}}</p></AcornText>
   <AcornButton v-if="deletion?.phase==='uncertain'||deletion?.phase==='rejected'||deletion?.phase==='checking'" variant="secondary" :loading="deletion.phase==='checking'"><button ref="checkButton" type="button" :disabled="deletion.phase==='checking'" @click="check">{{(deletion.phase==='checking'?checkingUncertain:deletion.phase==='uncertain')?'Check current memory':'Reload current memory'}}</button></AcornButton>
   <template v-if="view.record"><AcornHeading size="sm"><h3>Content</h3></AcornHeading><AcornText><p class="memory-content">{{view.record.content||'Empty content'}}</p></AcornText>
    <AcornHeading size="sm"><h3>Details</h3></AcornHeading><AcornInformationList><dl aria-label="Saved memory details"><div><dt>Kind</dt><dd>{{view.record.kind==='core'?'Core':'Archival'}}</dd></div><div><dt>Memory scope</dt><dd>{{view.record.scope==='user'?'User':'Agent'}}</dd></div><div v-if="view.record.agent_id"><dt>Agent ID</dt><dd>{{view.record.agent_id}}</dd></div><div><dt>Created</dt><dd><time :datetime="view.record.created_at">{{memoryDate(view.record.created_at)}}</time></dd></div><div><dt>Updated</dt><dd><time :datetime="view.record.updated_at">{{memoryDate(view.record.updated_at)}}</time></dd></div><div><dt>Expires</dt><dd><time v-if="view.record.valid_until" :datetime="view.record.valid_until">{{memoryDate(view.record.valid_until)}}</time><span v-else>No expiry</span></dd></div><div v-if="view.record.source_conversation_id"><dt>Source conversation ID</dt><dd>{{view.record.source_conversation_id}}</dd></div></dl></AcornInformationList>
   </template>
  </AcornStack></AcornBox>
 </AcornPanel>
</template>
<style scoped>.memory-content{white-space:pre-wrap;overflow-wrap:anywhere}</style>
