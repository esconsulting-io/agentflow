<script setup lang="ts">
import DrawerCompanionPanel from '../DrawerCompanionPanel.vue';
import DrawerRegion from '../DrawerRegion.vue';
import IntegrationConnectionResult from './IntegrationConnectionResult.vue';
import LoadingStatus from '../LoadingStatus.vue';
import { holdStartupWhile } from "../../composables/startup-readiness";
import {computed,nextTick,onBeforeUnmount,onMounted,ref,shallowRef,watch} from 'vue';
import {AcornBox,AcornButton,AcornContentSection,AcornConfirmationDialog,AcornForm,AcornFormField,AcornInlineAlert,AcornLoadingIndicator,AcornMainContent,AcornStack,AcornSurfaceHeader,AcornTextArea} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import CreateDrawer from '../CreateDrawer.vue';
import type {WorkspaceContext} from '../../lib/workspace-scope';
import type {ToolsRepository,ToolsOperationContext} from '../../lib/tools-repository';
import type {ToolsHost} from '../../lib/tools-workspace';
import {toolsContextKey} from '../../lib/tools-workspace';
import {TOOL_AUTHORING_PATH,safeToolsReturn} from '../../lib/tool-authoring';
import type {ToolDraftField} from '../../lib/tool-authoring';
import {useToolAuthoring} from '../../composables/useToolAuthoring';
import {useIntegrationReferences} from '../../composables/useIntegrationReferences';
import CustomApiIntegrationForm from './CustomApiIntegrationForm.vue';
import IntegrationReference from './IntegrationReference.vue';
import IntegrationTestRecovery from './IntegrationTestRecovery.vue';
import {toolsActiveElement} from '../../lib/tools-focus';
import AppIcon from '../AppIcon.vue';
import './tools.css';
defineOptions({inheritAttrs:false});
const props=defineProps<{search:string;context:WorkspaceContext;repository:ToolsRepository;menuOpen:boolean}>();
const emit=defineEmits<{navigate:[path:string,replace?:boolean];'open-navigation':[source:HTMLButtonElement];'focus-draft-field':[field:ToolDraftField]}>();
const heading=ref<HTMLHeadingElement|null>(null),message=ref(''),host=shallowRef<ToolsHost|null>(null),hostError=ref('');
const returnPath=computed(()=>safeToolsReturn(new URLSearchParams(props.search).get('return_to')));
const contextKey=computed(()=>toolsContextKey(props.context)),operationContext=computed<ToolsOperationContext|null>(()=>host.value?{key:contextKey.value,host:host.value}:null);
let hostRequest:AbortController|null=null,hostGeneration=0,hostAccessVersion=0;
async function resolveContext(signal:AbortSignal){const captured=contextKey.value,accessVersion=++hostAccessVersion,result=await props.repository.host(props.context,signal);if(captured!==contextKey.value||accessVersion!==hostAccessVersion||signal.aborted)throw new Error('The workspace changed.');host.value=result;return{key:captured,host:result};}
async function loadHost(){hostRequest?.abort();const current=hostRequest=new AbortController(),generation=++hostGeneration;host.value=null;hostError.value='';try{await resolveContext(current.signal);}catch{if(generation===hostGeneration&&!current.signal.aborted)hostError.value='The tool-authoring workspace could not be verified.';}}
const authoring=useToolAuthoring({context:()=>operationContext.value,search:()=>props.search,repository:()=>props.repository,resolveContext,consume:id=>{const params=new URLSearchParams(props.search);params.delete('prefill');if(id)params.set('conversation',id);emit('navigate',TOOL_AUTHORING_PATH+(params.size?'?'+params:''),true);},returnToTools:()=>emit('navigate',safeToolsReturn(new URLSearchParams(props.search).get('return_to'))),focus:field=>emit('focus-draft-field',field)});
const waitingForConversation=computed(()=>{
 const id=new URLSearchParams(props.search).get('conversation');
 return Boolean(id&&authoring.conversation.value?.conversation_id!==id);
});
const canSendMessage=computed(()=>authoring.writable.value&&!waitingForConversation.value&&!authoring.chatBusy.value&&!authoring.chatUnknown.value);
const integrationForm=ref<InstanceType<typeof CustomApiIntegrationForm>|null>(null),integrationReturn=shallowRef<HTMLElement|null>(null);
const references=useIntegrationReferences({context:()=>operationContext.value,repository:()=>props.repository,focus:field=>integrationForm.value?.focusField(field)}),integration=references.editor;
const integrationFormId=computed(()=>'authoring-integration-form-'+(integration.view.value?.identity??0));
const integrationTestOpen = ref(false), integrationTestSource = ref<HTMLElement | null>(null);
watch(() => integration.view.value?.identity, () => { integrationTestOpen.value = false; });
function integrationTestReturn() {
 const source = integrationTestSource.value;
 return source?.isConnected && !source.matches(':disabled') ? source : integrationTestButton.value;
}
const integrationTestButton=ref<HTMLButtonElement|null>(null);
watch(()=>integration.view.value?.testUnknown,async(unknown,previous)=>{if(unknown||!previous)return;const identity=integration.view.value?.identity;await nextTick();if(integration.view.value?.identity===identity&&document.activeElement===document.body&&!integrationTestButton.value?.disabled)integrationTestButton.value?.focus();});
let integrationAction:HTMLElement|null=null;
watch(()=>integration.view.value?.busy,async(busy,previous)=>{if(busy||!previous||!integrationAction)return;const target=integrationAction;integrationAction=null;await nextTick();if(target.isConnected&&!target.matches(':disabled')&&document.activeElement===document.body)target.focus({preventScroll:true});});
watch(()=>authoring.selected.value?.identity,id=>{if(id){references.reset();void references.load();}});
function refreshAccess(){const current=new AbortController(),captured=contextKey.value,expected=hostAccessVersion+1;return resolveContext(current.signal).catch(()=>{if(expected===hostAccessVersion&&captured===contextKey.value&&host.value)host.value={...host.value,permissions:{manage:false,approval:false,execute:false}};});}
function refreshFocusedAccess(){if(host.value?.state==='ready')void refreshAccess();}
watch([contextKey,()=>props.repository],loadHost,{immediate:true});
watch(()=>props.repository,(repository,_previous,cleanup)=>{const unsubscribe=repository.subscribeHost?.(value=>{host.value=value;});if(unsubscribe)cleanup(unsubscribe);},{immediate:true});
onMounted(()=>window.addEventListener('focus',refreshFocusedAccess));onBeforeUnmount(()=>{hostGeneration++;hostAccessVersion++;hostRequest?.abort();window.removeEventListener('focus',refreshFocusedAccess);});
async function send(){const text=message.value.trim();if(!text||!canSendMessage.value)return;message.value='';await authoring.sendText(text);}
function createIntegration(source:HTMLButtonElement){const view=authoring.selected.value;if(!view||view.journal||authoring.created(view)||!references.view.value.canCreate)return;integrationReturn.value=source;integration.open(null,source,null);}
function testIntegration(event: MouseEvent, save = false) {
 const source = event.currentTarget as HTMLElement;
 const view = integration.view.value;
 if (save) void integration.save(true);
 else void integration.test();
 if (!view?.busy) {
  integrationTestOpen.value = false;
  return;
 }
 integrationTestSource.value = source;
 integrationAction = source;
 integrationTestOpen.value = true;
}
function closeIntegration(){void integration.close(toolsActiveElement()??undefined);}
async function requestWorkspaceLeave(action:()=>void,origin?:HTMLElement){if(integration.view.value&&!await integration.close(origin))return false;return authoring.requestLeave(action,origin);}
function returnToTools(origin?:HTMLElement){void requestWorkspaceLeave(()=>emit('navigate',returnPath.value),origin);}
async function closeDraft(origin?:HTMLElement){if(integration.view.value){await integration.close(origin);return;}await authoring.closeArtifact(origin);}
const requiresLeaveGuard=computed(()=>Boolean(authoring.requiresLeaveGuard.value||integration.view.value));
const contextBlocked=computed(()=>Boolean(authoring.chatBusy.value||authoring.writing()||integration.view.value?.busy));
defineExpose({refreshAccess,focusHeading:()=>heading.value?.focus({preventScroll:true}),draftView:authoring.selected,draftEditable:authoring.editable,draftCanValidate:authoring.canValidate,draftCanSave:authoring.canSave,draftAvailableMessage:authoring.availableMessage,draftChange:authoring.change,draftValidate:authoring.validate,draftSave:authoring.save,draftRetry:()=>authoring.loadArtifact(),draftRetryContent:()=>authoring.persist(),draftRefreshContent:authoring.refreshContent,draftRefreshRegistration:()=>authoring.recoverRegistration(),draftFinishRegistration:()=>authoring.recoverRegistration(true),closeDraft,referencesView:references.view,selectIntegration:references.select,createIntegration,retryIntegrations:()=>references.load(),requiresLeaveGuard,contextBlocked,requestWorkspaceLeave});
holdStartupWhile(() => (!host.value && !hostError.value) || authoring.selected.value?.load === "loading");
</script>
<template>
 <main v-bind="$attrs" class="tool-authoring-workspace" aria-labelledby="tool-authoring-heading">
  <AcornSurfaceHeader><div slot="heading" class="agents-header-identity"><AcornButton variant="ghost" size="sm" class="tools-navigation-button"><button type="button" aria-label="Open navigation" :aria-expanded="menuOpen" aria-controls="agents-mobile-navigation" @click="emit('open-navigation',$event.currentTarget as HTMLButtonElement)"><AppIcon name="navigation.menu" data-acorn-button-icon="start"/></button></AcornButton><AcornHeading size="sm"><h1 id="tool-authoring-heading" ref="heading" tabindex="-1">Tool authoring</h1></AcornHeading></div><AcornButton slot="actions" variant="secondary" size="sm"><button type="button" @click="returnToTools($event.currentTarget as HTMLElement)">Return to Tools</button></AcornButton></AcornSurfaceHeader>
  <AcornMainContent variant="full-width" class="tool-authoring-conversation"><AcornBox><AcornStack>
   <AcornInlineAlert v-if="hostError" tone="critical" announcement="assertive">
    <div data-acorn-inline-alert-message><p>{{hostError}}</p></div>
    <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="loadHost">Retry authoring workspace</button></AcornButton></div>
   </AcornInlineAlert>
   <AcornText v-else-if="host?.state==='target-selection'" size="sm" role="status"><p>Choose a workspace to author a tool.</p></AcornText>
   <LoadingStatus v-else-if="host?.state!=='ready'" view message="Checking the tool-authoring workspace…" />
   <template v-else>
    <AcornInlineAlert v-if="authoring.chatError.value" tone="critical" announcement="assertive">
     <div data-acorn-inline-alert-message><p>{{authoring.chatError.value}}</p></div>
     <div v-if="authoring.retryTarget.value" data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="authoring.retryChat">{{authoring.retryTarget.value.kind==='read'?'Retry loading conversation':'Retry authoring message'}}</button></AcornButton></div>
    </AcornInlineAlert>
    <AcornText v-if="canSendMessage&&!authoring.chatError.value&&!authoring.conversation.value" size="sm" tone="secondary"><p>Describe what the tool should do, what inputs it needs, and any constraints.</p></AcornText>
    <AcornText v-if="authoring.chatNotice.value" size="sm"><p>{{authoring.chatNotice.value}}</p></AcornText>
    <article v-for="entry in authoring.conversation.value?.messages??[]" :key="entry.id" :aria-label="entry.role==='user'?'Your message':'Assistant message'"><AcornStack><AcornText size="sm"><p><strong>{{entry.role==='user'?'You':'Assistant'}}</strong></p></AcornText><AcornText size="sm"><p>{{entry.text}}</p></AcornText></AcornStack></article>
    <template v-if="authoring.chatBusy.value"><AcornLoadingIndicator aria-hidden="true"/><AcornText size="sm" role="status"><p>{{waitingForConversation?'Loading the authoring conversation…':'Generating a tool-authoring response…'}}</p></AcornText></template>
    <article v-for="artifact in authoring.conversation.value?.artifacts??[]" :key="artifact.id"><AcornContentSection><AcornHeading slot="heading" size="sm"><h2>{{artifact.title}}</h2></AcornHeading><AcornStack><template v-if="!artifact.complete"><AcornLoadingIndicator aria-hidden="true"/><AcornText size="sm"><p>Generating draft…</p></AcornText></template><AcornButton variant="secondary" size="sm"><button :id="'authoring-draft-'+artifact.id" type="button" :disabled="!artifact.complete" :aria-label="'Open draft '+artifact.title" :aria-expanded="authoring.selected.value?.ref.id===artifact.id" @click="authoring.openArtifact(artifact,$event.currentTarget as HTMLElement)">Open draft</button></AcornButton></AcornStack></AcornContentSection></article>
   </template>
  </AcornStack></AcornBox></AcornMainContent>
  <AcornBox v-if="host?.state==='ready'&&!waitingForConversation"><AcornForm layout="vertical" control-size="sm"><form @submit.prevent="send"><AcornStack><AcornTextArea><AcornFormField label="Message"><textarea v-model="message" name="message" rows="3" :disabled="!canSendMessage"></textarea></AcornFormField></AcornTextArea><div class="tool-settings-actions"><AcornButton variant="primary" size="sm" :loading="authoring.chatBusy.value"><button type="submit" :disabled="!message.trim()||!canSendMessage">Send message</button></AcornButton></div></AcornStack></form></AcornForm></AcornBox>
 </main>
 <Teleport to="body"><AcornConfirmationDialog :open="authoring.leaveOpen.value" :final-focus-element="authoring.leaveReturn.value" @confirmation-action="authoring.decideLeave($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content class="mcp-leave-dialog"><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Unsaved tool draft</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>Discard only the local changes that have not been saved? Previously saved artifact content will remain available.</p></AcornText></AcornBox></div><footer class="tool-settings-actions"><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Keep editing</button></AcornButton><AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Discard unsaved changes</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport>
 <Teleport to="body">
 <CreateDrawer v-if="integration.view.value" open :title="integration.view.value.mode==='create'?'New integration':integration.view.value.record?.display_name??'New integration'"
  heading-id="authoring-integration-heading" :form-id="integrationFormId" submit-label="Save integration"
  close-aria-label="Close integration settings" :close-disabled="Boolean(integration.view.value.busy)"
  :submit-disabled="Boolean(integration.view.value.busy)||!integration.editable.value||Boolean(integration.view.value.journal)"
  :initial-focus="null" :return-focus="integrationReturn" :companion-open="integrationTestOpen" companion-label="Connection test"
  @close="closeIntegration" @close-companion="integrationTestOpen = false">
 <AcornStack>
  <AcornText v-if="!integrationTestOpen && integration.view.value.error" size="sm" role="alert"><p>{{integration.view.value.error}}</p></AcornText>
  <AcornText v-if="integration.view.value.message" size="sm" role="status"><p>{{integration.view.value.message}}</p></AcornText>
  <CustomApiIntegrationForm ref="integrationForm" :draft="integration.view.value.draft" :editing="integration.view.value.mode==='edit'" :configured="Boolean(integration.view.value.record?.configured)" :busy="Boolean(integration.view.value.busy)||!integration.editable.value||Boolean(integration.view.value.journal)" :errors="integration.view.value.fields" :form-id="integrationFormId" @change="integration.change" @submit="integration.save()"/>
  <template v-if="!integrationTestOpen && integration.view.value.busy"><AcornLoadingIndicator aria-hidden="true"/><AcornText size="sm" role="status"><p>{{integration.view.value.busy==='test'?'Testing connection…':integration.view.value.busy==='refresh'?'Checking saved integration…':'Saving integration…'}}</p></AcornText></template>
  <AcornText v-if="!integrationTestOpen && integration.view.value.testResult&&!integration.view.value.busy" size="sm" :role="integration.view.value.testResult.ok?'status':'alert'"><p>{{integration.view.value.testResult.message}}</p></AcornText>
  <AcornButton v-if="integration.view.value.record&&integration.testAvailable.value" variant="secondary" size="sm"><button ref="integrationTestButton" type="button" :disabled="Boolean(integration.view.value.busy)||!integration.canTest.value" :aria-describedby="integration.view.value.testUnknown?integrationFormId+'-test-recovery':undefined" @click="testIntegration($event)">Test connection</button></AcornButton>
  <AcornButton v-if="!integrationTestOpen && (integration.view.value.journal||integration.view.value.testResult?.readbackPending)&&!integration.view.value.busy" variant="secondary" size="sm"><button type="button" @click="integration.refresh">Check saved integration</button></AcornButton>
  <IntegrationTestRecovery v-if="!integrationTestOpen && integration.view.value.testUnknown&&integration.view.value.testRequest" :request="integration.view.value.testRequest" :reviewed="integration.view.value.testReviewed" :busy="Boolean(integration.view.value.busy)" :pending-save="Boolean(integration.view.value.journal)" :editable="integration.editable.value" :available="integration.testAvailable.value" :description-id="integrationFormId+'-test-recovery'" @reviewed="integration.reviewTest" @resolve="integration.resolveTest"/>
  <IntegrationReference v-if="integration.view.value.record" :record="integration.view.value.record"/>
 </AcornStack>
 <template v-if="integration.testAvailable.value" #footer-actions><AcornButton variant="secondary" size="sm"><button type="button" :disabled="Boolean(integration.view.value.busy)||!integration.editable.value||Boolean(integration.view.value.journal)||integration.view.value.testUnknown" :aria-describedby="integration.view.value.testUnknown?integrationFormId+'-test-recovery':undefined" @click="testIntegration($event,true)">Save and test</button></AcornButton></template>
 <template #companion="{ compact }">
   <DrawerCompanionPanel id="authoring-connection-test" :open="integrationTestOpen" :compact="compact"
     title="Connection test" :return-focus="integrationTestReturn" @close="integrationTestOpen = false">
     <DrawerRegion v-if="integrationTestOpen && integration.view.value">
       <IntegrationConnectionResult :view="integration.view.value" :editable="integration.editable.value"
         :available="integration.testAvailable.value" :description-id="integrationFormId + '-test-recovery'"
         @review="integration.reviewTest" @resolve="integration.resolveTest">
         <AcornButton v-if="(integration.view.value.journal || integration.view.value.testResult?.readbackPending) && !integration.view.value.busy"
           variant="secondary" size="sm"><button type="button" @click="integration.refresh">Check saved integration</button></AcornButton>
       </IntegrationConnectionResult>
     </DrawerRegion>
   </DrawerCompanionPanel>
 </template>
 </CreateDrawer>
 <AcornConfirmationDialog v-if="integration.leaveOpen.value&&integration.view.value" :open="integration.leaveOpen.value" :final-focus-element="integration.leaveReturn.value" @confirmation-action="integration.decide($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content class="mcp-leave-dialog"><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Unsaved changes</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>Discard unsaved integration fields and the entered credential?</p></AcornText></AcornBox></div><footer class="tool-settings-actions"><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Keep editing</button></AcornButton><AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Discard changes</button></AcornButton></footer></section></AcornConfirmationDialog>
 </Teleport>

</template>
