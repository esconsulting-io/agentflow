<script setup lang="ts">
import {computed,nextTick,onBeforeUnmount,onMounted,ref,shallowRef,watch} from 'vue';
import {mountChatWorkflow} from '@es-agentflow/acorn-ui-elements';
import type {ArtifactResultItemValue,ChatWorkflowHandle,ComposerSendDetail,ComposerChangeDetail,MainAgentTurnValue} from '@es-agentflow/acorn-ui-elements';
import {AcornSplitLayout,AcornMainWorkArea,AcornSurfaceHeader,AcornHeading,AcornButton,AcornPanel,AcornBox,AcornText,AcornInlineAlert,AcornConfirmationDialog,AcornLoadingIndicator} from '@es-agentflow/acorn-ui-vue';
import type {ChatArtifactAuthoring,AuthoringTurn} from '../../lib/chat-artifact-authoring';
import {artifactAuthoringText,assistantResponseBlocks} from '../../lib/chat-artifact-presentation';
import {chatArtifactIcon} from '../../lib/icons';
import type {ChatSkillsAuthoring,SkillsAuthoringTurn} from '../../lib/chat-skills-authoring';
import type {ArtifactDraftOccurrence} from '../../lib/artifact-authoring';
import type {SkillsAuthoringContent,SkillsAuthoringOccurrence} from '../../lib/skills-authoring';
import SkillDraftArtifact from '../skills/SkillDraftArtifact.vue';
import NativeChatItem from './NativeChatItem.vue';
import RendererDraft from '../../artifacts/RendererDraft.vue';
import AppIcon from '../AppIcon.vue';
const props=defineProps<{controller:ChatArtifactAuthoring|ChatSkillsAuthoring;menuOpen:boolean}>();
const emit=defineEmits<{'open-navigation':[button:HTMLButtonElement];'create-skill':[content:SkillsAuthoringContent]}>();
const revision=ref(0),state=computed(()=>{void revision.value;return {...props.controller.state};}),workflow=shallowRef<ChatWorkflowHandle|null>(null),target=ref<HTMLElement|null>(null),badge=ref<HTMLElement|null>(null),actions=ref<HTMLElement|null>(null),heading=ref<HTMLElement|null>(null),panelHeading=ref<HTMLElement|null>(null),split=ref<{element:HTMLElement|null}|null>(null),narrow=ref(false);
let unsubscribe:(()=>void)|undefined,resize:ResizeObserver|undefined,origin:HTMLElement|null=null;
const skillController=computed(()=>props.controller.kind==='skills'?props.controller:null);
const artifactController=computed(()=>props.controller.kind==='artifact'?props.controller:null);
const artifactState=computed(()=>{void revision.value;return artifactController.value?.state;});
const skillState=computed(()=>{void revision.value;const current=skillController.value?.state;return current ? {...current} : undefined;});
const skillDraft=ref<InstanceType<typeof SkillDraftArtifact>|null>(null);
const panelOpen=computed(()=>Boolean(state.value.selected||artifactState.value?.selectionRequest));
const panelLabel=computed(()=>skillController.value?'Skill draft':'Artifact draft');
const session=computed(()=>{void revision.value;return artifactState.value?.session;}),sessionState=computed(()=>{void revision.value;return session.value?.state;}),running=computed(()=>{void revision.value;return props.controller.running;});
const startingSkillConversation = computed(() => skillState.value?.phase === 'starting');
const leaveDialogKey = ref(0);
watch(() => state.value.leaveOpen, open => {
  if (open) leaveDialogKey.value++;
}, { flush: 'sync' });
const value=(turn:AuthoringTurn|SkillsAuthoringTurn):MainAgentTurnValue=>{
 const streaming=turn.status==='pending';
 const content=artifactAuthoringText(turn.response,streaming);
 return{id:turn.id,label:'Assistant response',agent:{id:'authoring-assistant',name:'Assistant'},status:turn.status,blocks:assistantResponseBlocks(content,streaming),streamState:streaming?'streaming':turn.status==='completed'?'ready':'interrupted',...(streaming?{live:{phase:'working',message:'Working on it...'}}:{}),...(turn.error?{error:{label:'Response interrupted',message:turn.error}}:{})};
};
function sync(){if(workflow.value)workflow.value.composer.availability=startingSkillConversation.value?{status:'pending',message:''}:skillState.value&&skillState.value.phase!=='ready'?{status:'blocked',reason:skillState.value.message||'Start a new skill conversation before sending.'}:props.controller.running?{status:'pending',message:''}:{status:'available'};}
function send(event:Event){const detail=(event as CustomEvent<ComposerSendDetail>).detail,text=detail.draft.parts.map(part=>part.type==='text'?part.text:part.label).join('');if(props.controller.send(text)){workflow.value?.composer.acknowledge(detail);workflow.value?.focus();sync();}}
function change(event:Event){props.controller.setDraft((event as CustomEvent<ComposerChangeDetail>).detail.draft.parts.map(part=>part.type==='text'?part.text:part.label).join(''));}
async function open(turn:AuthoringTurn|SkillsAuthoringTurn,index:number){
 let active:Element|null=document.activeElement;while(active?.shadowRoot?.activeElement)active=active.shadowRoot.activeElement;
 const target=active instanceof HTMLElement?active:null,item=turn.occurrences[index]!;
 const allowed='type' in item&&item.type==='draft_skill'?await skillController.value?.open(item):await artifactController.value?.open(item as ArtifactDraftOccurrence);
 if(allowed){origin=target;await nextTick();if(skillController.value)skillDraft.value?.focusHeading();else panelHeading.value?.focus({preventScroll:true});}
}
async function close(){if(await props.controller.close()){await nextTick();requestAnimationFrame(()=>{if(panelOpen.value)return;const active=document.activeElement;if(active instanceof HTMLElement&&active!==document.body&&active.getClientRects().length&&!active.closest('[inert],[hidden]'))return;if(origin?.isConnected&&origin.getClientRects().length&&!origin.closest('[inert],[hidden]'))origin.focus({preventScroll:true});else heading.value?.focus({preventScroll:true});});}}
function resultValue(occurrence:ArtifactDraftOccurrence|SkillsAuthoringOccurrence):ArtifactResultItemValue {
  const skill = 'type' in occurrence && occurrence.type === 'draft_skill';
  return {
    id: occurrence.occurrenceId, artifactId: occurrence.artifactId,
    type: skill ? 'Skill' : 'Artifact renderer', label: skill ? 'Skill draft' : 'Artifact draft', summary: '',
    presentation: 'inline', icon: chatArtifactIcon(skill ? 'draft_skill' : 'draft_artifact_renderer'),
    state: 'ready', statusLabel: 'discarded' in occurrence && occurrence.discarded ? 'Discarded' : 'finalized' in occurrence && occurrence.finalized ? 'Saved' : undefined,
    selected: state.value.selected?.occurrenceId === occurrence.occurrenceId,
    actions: [{ id: 'open-artifact', label: skill ? 'Open skill draft' : 'Open artifact draft' }],
  };
}
onMounted(async()=>{
 unsubscribe=props.controller.subscribe(()=>{revision.value++;sync();});
 workflow.value=mountChatWorkflow(target.value!,{transcriptKey:state.value.intent!.id,label:skillController.value?'Messages in skill design':'Messages in artifact design',composerLabel:'Message'});
 workflow.value.composer.replaceDraft({parts:[{type:'text',text:state.value.draft}],attachments:[]});workflow.value.composer.addEventListener('composer-change',change);workflow.value.composer.addEventListener('composer-send-request',send);sync();
 const node=split.value?.element;if(node){const measure=()=>{narrow.value=node.getBoundingClientRect().width<700;};resize=new ResizeObserver(measure);resize.observe(node);measure();}
 await nextTick();if(skillController.value)void skillController.value.start();else if(artifactState.value?.seedPending)workflow.value.composer.querySelector<HTMLButtonElement>('[data-acorn-composer-send]')?.click();
});
watch(skillDraft,editor=>skillController.value?.bindEditor(editor));
onBeforeUnmount(()=>{skillController.value?.bindEditor(null);resize?.disconnect();unsubscribe?.();workflow.value?.composer.removeEventListener('composer-change',change);workflow.value?.composer.removeEventListener('composer-send-request',send);workflow.value?.dispose();});
defineExpose({focusHeading:()=>heading.value?.focus({preventScroll:true}),get requiresLeaveGuard(){return props.controller.requiresLeaveGuard;},requestWorkspaceLeave:props.controller.requestWorkspaceLeave});
</script>
<template>
 <AcornSplitLayout ref="split" class="chat-workspace" :view="panelOpen ? narrow ? 'companion' : 'split' : 'primary'" primary-label="Conversation" :companion-label="panelLabel" @split-dismiss-request="$event.preventDefault();close()">
  <template #primary><AcornMainWorkArea width="full" inset="none" class="chat-main" variant="shell-navigation" landmark="standalone" main-content-scroll="none" section-navigation-hidden>
   <template #surface-header><AcornSurfaceHeader><div slot="heading" class="chat-heading"><AcornButton variant="ghost" size="sm"><button type="button" aria-label="Open navigation" :aria-expanded="menuOpen" @click="emit('open-navigation',$event.currentTarget as HTMLButtonElement)"><AppIcon name="navigation.menu" data-acorn-button-icon="start" /></button></AcornButton><AcornHeading size="sm"><h1 id="chat-heading" ref="heading" tabindex="-1">Chat</h1></AcornHeading></div><AcornButton slot="actions" variant="ghost" size="sm"><button type="button" aria-label="New conversation" @click="controller.newConversation()">New conversation</button></AcornButton></AcornSurfaceHeader></template>
   <template #main-content><div class="chat-content"><AcornBox v-if="skillState?.message"><AcornInlineAlert tone="critical" announcement="assertive"><div data-acorn-inline-alert-message>{{skillState.message}}</div></AcornInlineAlert></AcornBox><div ref="target" class="chat-conversation">
    <Teleport v-if="workflow" :to="workflow.transcript">
      <li v-if="startingSkillConversation" class="acorn-chat-workflow__progress-row" data-centered>
        <div class="chat-loading-status" role="status">
          <AcornLoadingIndicator />
          <AcornText><p>Starting a new skill conversation…</p></AcornText>
        </div>
      </li>
      <template v-for="turn in state.turns" :key="turn.id"><li :id="`${turn.id}-user`" data-scroll-anchor><NativeChatItem kind="user-message-item" :value="{id:`${turn.id}-user`,label:'Your message',author:'You',plainText:turn.text,blocks:[],attachments:[]}" /></li><li :id="`${turn.id}-response`"><NativeChatItem kind="main-agent-turn" :value="value(turn)" /><NativeChatItem v-for="(occurrence,index) in turn.occurrences" :key="`${occurrence.artifactId}-${occurrence.attemptId}-${occurrence.occurrenceId}`" kind="artifact-result-item" :value="resultValue(occurrence)" @action="open(turn,index)" /><AcornButton v-if="turn === state.turns.at(-1) && ['failed','cancelled'].includes(turn.status)" variant="ghost" size="sm"><button type="button" @click="controller.retry()">Retry response</button></AcornButton></li></template>
    </Teleport>
    <Teleport v-if="workflow" :to="workflow.controls"><AcornButton v-if="running" variant="secondary" size="sm"><button type="button" @click="controller.stop()">Stop response</button></AcornButton></Teleport>
   </div></div></template>
  </AcornMainWorkArea></template>
  <template #companion><SkillDraftArtifact v-if="skillController?.host && skillState?.selected" ref="skillDraft" class="chat-artifact" :occurrence="skillState.selected" :host="skillController.host" @close="close" @draft-state="skillController.editorChanged()" @create="emit('create-skill',$event)" /><AcornPanel v-else-if="artifactController && artifactState && panelOpen" class="chat-artifact" :body-scroll="artifactState.selectionRequest && artifactState.loading ? 'content' : 'panel'" label="Artifact draft" dismiss-action="close" dismiss-label="Close artifact draft" @panel-dismiss-request="close">
   <div slot="header" class="chat-heading"><AcornHeading size="sm"><h2 ref="panelHeading" tabindex="-1">{{ artifactState.intent?.seed.label || 'Artifact draft' }}</h2></AcornHeading><span ref="badge" /></div>
   <div slot="actions" ref="actions">
     <AcornButton v-if="artifactState.selected && !artifactState.selected.draft && !artifactState.selected.finalized && artifactState.selected.canSave && !artifactState.recovery" variant="primary" size="sm" :loading="artifactState.draftActionBusy"><button type="button" :disabled="artifactState.draftActionBusy" @click="artifactController.finalizeMalformed()">Create</button></AcornButton>
   </div>
   <AcornBox v-if="state.message && (!session || state.message !== sessionState?.message)"><AcornInlineAlert tone="critical" announcement="assertive"><div data-acorn-inline-alert-message>{{ state.message }}</div></AcornInlineAlert></AcornBox>
   <AcornBox v-if="artifactState.selectionRequest" :class="{'chat-loading-panel':artifactState.loading}">
     <div v-if="artifactState.loading" class="chat-loading-status" role="status">
       <AcornLoadingIndicator />
       <AcornText><p>Loading artifact draft…</p></AcornText>
     </div>
     <template v-else>
       <AcornText role="status"><p>The selected artifact draft could not be loaded.</p></AcornText>
       <AcornButton variant="secondary" size="sm"><button type="button" @click="artifactController.open(artifactState.selectionRequest!)">Retry loading artifact draft</button></AcornButton>
     </template>
   </AcornBox>
   <fieldset class="chat-renderer-boundary" :disabled="Boolean(artifactState.recovery) || artifactState.loading"><RendererDraft v-if="session && artifactState.selected" :key="artifactState.selected.artifactId" :session="session" :header-status="badge ?? undefined" :header-actions="actions ?? undefined"
     :name="artifactState.intent?.seed.label ?? 'artifact draft'" :content="artifactState.selected.content" :blocked="running || Boolean(artifactState.recovery) || artifactState.draftActionBusy || artifactState.loading" @discard="artifactController.discardDraft()" /></fieldset>
   <AcornBox v-if="artifactState.selected && !session && !artifactState.selected.draft"><AcornText><p>{{ artifactState.selected.finalized ? 'Saved. The renderer definition is unavailable.' : 'The renderer definition is unavailable or unsupported.' }}</p></AcornText></AcornBox>
   <div v-if="artifactState.recovery" slot="footer" class="chat-renderer-actions"><AcornButton variant="secondary" size="sm" :loading="artifactState.loading"><button type="button" :disabled="artifactState.loading" @click="artifactController.recover()">{{ artifactState.recovery === 'draft' ? 'Check saved draft' : artifactState.recovery === 'conflict' ? 'Reload current values' : 'Check saved artifact' }}</button></AcornButton></div>
  </AcornPanel></template>
 </AcornSplitLayout>
 <Teleport to="body"><AcornConfirmationDialog :key="leaveDialogKey" :open="state.leaveOpen" @confirmation-action="$event.detail.action === 'confirm' ? controller.discardChanges() : controller.keepEditing()"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>{{skillController?'Unsaved skill changes':'Unsaved artifact changes'}}</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText><p data-acorn-confirmation-dialog-message>Discard these changes before leaving this draft?</p></AcornText></AcornBox></div><footer class="chat-renderer-actions"><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Keep editing</button></AcornButton><AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Discard changes</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport>
</template>
