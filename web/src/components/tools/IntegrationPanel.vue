<script setup lang="ts">
import DrawerPaneLayout from '../DrawerPaneLayout.vue';
import DrawerCompanionPanel from '../DrawerCompanionPanel.vue';
import DrawerRegion from '../DrawerRegion.vue';
import IntegrationConnectionResult from './IntegrationConnectionResult.vue';
import DrawerSaveViewport from '../settings/DrawerSaveViewport.vue';
import DrawerDeleteMenu from '../DrawerDeleteMenu.vue';
import CreateDrawer from '../CreateDrawer.vue';
import SettingsSection from "../settings/SettingsSection.vue";
import {computed,nextTick,ref,watch} from 'vue';
import type {Component} from 'vue';
import {AcornBox,AcornButton,AcornConfirmationDialog,AcornContentSection,AcornForm,AcornFormField,AcornInformationList,AcornInlineAlert,AcornInput,AcornLoadingIndicator,AcornPanel,AcornStack} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import UnsavedChangesFooter from '../settings/UnsavedChangesFooter.vue';
import {externalIntegrationCredentialLabel,externalIntegrationKeyStatus,integrationMetadataKey} from '../../lib/integration-settings';
import {integrationConnectionLabel} from '../../lib/integration-testing';
import CustomApiIntegrationForm from './CustomApiIntegrationForm.vue';
import IntegrationReference from './IntegrationReference.vue';
import IntegrationTestRecovery from './IntegrationTestRecovery.vue';
import {toolsActiveElement} from '../../lib/tools-focus';
import type {IntegrationEditorView} from '../../composables/useIntegrationSettings';
import type {IntegrationField} from '../../lib/integration-settings';
import {integrationAuthLabel} from '../../lib/integration-settings';
const props=defineProps<{view:IntegrationEditorView;editable:boolean;canTest:boolean;testAvailable:boolean;canRemoveCredential:boolean}>();
const emit=defineEmits<{change:[field:IntegrationField|'auth',value:string];save:[];clear:[];saveAndTest:[];test:[];refresh:[];removeCredential:[];reviewTest:[reviewed:boolean];resolveTest:[];close:[origin:HTMLElement|undefined]}>();
const heading=ref<HTMLHeadingElement|null>(null),form=ref<InstanceType<typeof CustomApiIntegrationForm>|null>(null),testButton=ref<HTMLButtonElement|null>(null);
const createDrawer=ref<InstanceType<typeof CreateDrawer>|null>(null);
const creating=computed(()=>props.view.mode==='create');
const surface=computed<Component>(()=>creating.value?CreateDrawer:AcornPanel);
const credentialInput=ref<HTMLInputElement|null>(null),removeMenu=ref<InstanceType<typeof DrawerDeleteMenu>|null>(null),removeOpen=ref(false);
const keyStatus=computed(()=>props.view.record?externalIntegrationKeyStatus(props.view.record):undefined);
const showRemove=computed(()=>props.view.mode==='credential'&&keyStatus.value?.configured&&keyStatus.value.source==='tenant');
const formId=computed(()=>'integration-form-'+props.view.identity);
const dirty=computed(()=>integrationMetadataKey(props.view.draft)!==props.view.baseline||props.view.draft.key!=='');
const saving=computed(()=>Boolean(props.view.busy&&['update','configure'].includes(props.view.busy)));
const needsSavedStateCheck=computed(()=>Boolean(props.view.journal||props.view.credentialPending&&props.editable||props.view.testResult?.readbackPending));
const canRefreshUnknownTest=computed(()=>props.view.testUnknown&&props.testAvailable&&!needsSavedStateCheck.value);
const canCheckSavedState=computed(()=>!props.view.busy&&(needsSavedStateCheck.value||canRefreshUnknownTest.value));
const removeReason=computed(()=>{
 if(props.canRemoveCredential)return '';
 if(props.view.busy)return 'Wait for the current operation to finish.';
 if(props.view.credentialPending)return 'Check the saved integration before removing its key.';
 if(dirty.value)return 'Save or clear your draft before removing the saved key.';
 return 'Removing organization keys is unavailable in this workspace.';
});
const recoveryDescriptionId=computed(()=>formId.value+'-test-recovery');
const installation=computed(()=>{
 const record=props.view.record;
 if(record&&externalIntegrationCredentialLabel(record))return record.configured?'Installed':'Not installed';
 return record?.kind==='custom_api'?'Custom API':props.view.reference.installation||'Installed';
});
const credentials=computed(()=>{
 const record=props.view.record;
 if(!record)return props.view.reference.credentials||'Unavailable';
 return externalIntegrationCredentialLabel(record)??(record.auth_scheme==='none'?'No authentication':record.configured?'Configured':'Needs API key');
});
const connection=computed(()=>integrationConnectionLabel(props.view.record,props.view.testUnconfirmed,props.view.testResult,keyStatus.value?'No saved result':props.view.reference.connection||'Not tested'));
const testOpen = ref(false);
const testSource = ref<HTMLElement | null>(null);
watch(()=>props.view.identity,()=>{removeOpen.value=false;testOpen.value=false;});
function testReturn() {
 const source = testSource.value;
 return source?.isConnected && !source.matches(':disabled') ? source : testButton.value?.disabled ? heading.value : testButton.value ?? heading.value;
}
function decideRemove(confirm:boolean){
 removeOpen.value=false;
 if(confirm&&props.canRemoveCredential)emit('removeCredential');
}
let actionFocus:{element:HTMLElement;identity:number}|null=null;
function runTest(event: MouseEvent, save = false) {
 const source = event.currentTarget as HTMLElement;
 const view = props.view;
 if (save) emit('saveAndTest');
 else emit('test');
 if (!view.busy) {
  testOpen.value = false;
  return;
 }
 testSource.value = source;
 actionFocus = { element: source, identity: view.identity };
 testOpen.value = true;
}
watch(()=>props.view.busy,async(busy,previous)=>{if(busy||!previous||!actionFocus)return;const target=actionFocus;actionFocus=null;await nextTick();if(props.view.identity===target.identity&&target.element.isConnected&&!target.element.matches(':disabled')&&document.activeElement===document.body)target.element.focus({preventScroll:true});});
watch(()=>props.view.testUnknown,async(unknown,previous)=>{if(unknown||!previous)return;const identity=props.view.identity;await nextTick();if(props.view.identity===identity&&document.activeElement===document.body&&!testButton.value?.disabled)testButton.value?.focus();});
function close(){emit('close',toolsActiveElement()??undefined);}
defineExpose({testOpen,focusHeading:()=>creating.value?createDrawer.value?.focusHeading():heading.value?.focus({preventScroll:true}),focusField:async(field:IntegrationField)=>{if(props.view.mode==='credential')credentialInput.value?.focus();else form.value?.focusField(field);},requestClose:close});
</script>
<template>
 <DrawerPaneLayout :id="creating ? undefined : 'integration-panel'" :open="testOpen && !creating"
   label="Integration settings" companion-label="Connection test" @close="testOpen = false" @close-drawer="close">
 <component :is="surface" ref="createDrawer" :id="creating ? 'integration-panel' : undefined"
  v-bind="creating ? {
    open: true, title: 'New integration', headingId: 'create-integration-heading', formId,
    submitLabel: 'Save integration', submitDisabled: Boolean(view.busy) || !editable || Boolean(view.journal),
    busy: Boolean(view.busy) && view.busy !== 'refresh' && view.busy !== 'test',
    closeAriaLabel: 'Close integration settings', closeDisabled: Boolean(view.busy),
    initialFocus: null, returnFocus: view.source, companionOpen: testOpen, companionLabel: 'Connection test',
  } : { bodyScroll: 'content', label: 'Integration settings', dismissAction: 'close', dismissLabel: 'Close integration settings' }"
  @close="close" @panel-dismiss-request="close" @close-companion="testOpen = false">
  <AcornHeading v-if="!creating" slot="header" size="sm"><h2 ref="heading" tabindex="-1">{{view.record?.display_name??view.reference.name}}</h2></AcornHeading>
  <DrawerDeleteMenu v-if="showRemove" ref="removeMenu" slot="actions" label="Remove organization key"
   :disabled-reason="removeReason" @select="removeOpen=true" />
  <DrawerSaveViewport>
  <component :is="creating ? 'div' : DrawerRegion"><AcornStack>
   <AcornInlineAlert v-if="!testOpen && (view.error || canCheckSavedState)" tone="warning" announcement="assertive">
    <div data-acorn-inline-alert-message><AcornText size="sm"><p>{{view.error||'Check which integration settings were saved.'}}</p></AcornText></div>
    <div v-if="canCheckSavedState" data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('refresh')">{{canRefreshUnknownTest?'Refresh saved settings':'Check saved integration'}}</button></AcornButton></div>
   </AcornInlineAlert>
   <AcornText v-if="view.message" role="status" size="sm"><p>{{view.message}}</p></AcornText>
   <template v-if="view.mode==='reference'"><AcornText size="sm"><p>This integration is read-only in the current workspace.</p></AcornText><AcornText size="sm"><p>{{view.record?.description??view.reference.description}}</p></AcornText><AcornInformationList><dl><div><dt>Integration ID</dt><dd>{{view.record?.id??view.reference.id}}</dd></div><div v-if="view.record"><dt>Auth</dt><dd>{{integrationAuthLabel(view.record.auth_scheme)}}</dd></div><div v-if="view.record?.base_url"><dt>API URL</dt><dd>{{view.record.base_url}}</dd></div></dl></AcornInformationList><AcornButton v-if="view.record?.docs_url" variant="link" size="sm"><a :href="view.record.docs_url" target="_blank" rel="noopener noreferrer">Documentation</a></AcornButton></template>
   <AcornForm v-else-if="view.mode==='credential'" layout="vertical" control-size="sm">
     <form data-acorn-settings-widths :id="formId" novalidate aria-label="Integration credentials" @submit.prevent="emit('save')">
      <AcornInput>
       <AcornFormField label="API key (required)" :error-message="view.fields.key??''" :help-text="keyStatus?.source==='platform'?`Tools using ${view.record?.display_name} will use this key in place of the platform key.`:''">
        <input ref="credentialInput" name="api_key" type="password" autocomplete="new-password" required
         :value="view.draft.key" :disabled="Boolean(view.busy)||!editable||view.credentialPending"
         :aria-invalid="Boolean(view.fields.key)" @input="emit('change','key',($event.target as HTMLInputElement).value)" />
       </AcornFormField>
      </AcornInput>
     </form>
   </AcornForm>
   <SettingsSection v-else title="Connection settings" :variant="creating ? 'form' : 'card'"><CustomApiIntegrationForm ref="form" :draft="view.draft" :editing="view.mode==='edit'" :configured="Boolean(view.record?.configured)" :busy="Boolean(view.busy)||!editable||Boolean(view.journal)" :errors="view.fields" :form-id="formId" @change="(field,value)=>emit('change',field,value)" @submit="emit('save')"/></SettingsSection>
   <AcornContentSection v-if="view.mode!=='create'" role="region" aria-label="Saved integration status"><AcornHeading slot="heading" size="sm"><h3>Saved status</h3></AcornHeading><AcornInformationList><dl><div><dt>Installation</dt><dd>{{installation}}</dd></div><div><dt>Credentials</dt><dd>{{credentials}}</dd></div><div><dt>Connection test</dt><dd>{{connection}}</dd></div><div v-if="view.mode==='edit'&&view.record?.description&&view.record.description!==view.record.display_name"><dt>Description</dt><dd>{{view.record.description}}</dd></div></dl></AcornInformationList></AcornContentSection>
   <template v-if="view.record?.kind==='custom_api'||view.mode==='credential'&&testAvailable&&view.record?.configured"><AcornText size="sm"><p>Test connection uses the saved settings.</p></AcornText><AcornButton v-if="testAvailable" variant="secondary" size="sm" :loading="view.busy==='test'"><button ref="testButton" type="button" :disabled="Boolean(view.busy)||!canTest" :aria-describedby="view.testUnknown?recoveryDescriptionId:undefined" @click="runTest($event)">Test connection</button></AcornButton><AcornButton v-if="view.mode==='edit'&&testAvailable&&dirty" variant="secondary" size="sm"><button type="button" :disabled="Boolean(view.busy)||!editable||Boolean(view.journal)||view.testUnknown" :aria-describedby="view.testUnknown?recoveryDescriptionId:undefined" @click="runTest($event,true)">Save and test</button></AcornButton></template>
   <AcornText v-if="!testOpen && view.testResult?.ok&&!view.busy" size="sm" role="status"><p>{{view.testResult.message}}</p></AcornText>
   <AcornInlineAlert v-else-if="!testOpen && view.testResult&&!view.busy&&!view.error" tone="warning" announcement="assertive">
    <div data-acorn-inline-alert-message><AcornText size="sm"><p>{{view.testResult.message}}</p></AcornText></div>
   </AcornInlineAlert>
   <template v-if="view.busy && !testOpen"><AcornLoadingIndicator aria-hidden="true"/><AcornText size="sm" role="status"><p>{{view.busy==='test'?'Testing connection…':view.busy==='refresh'?'Checking saved integration…':view.busy==='remove'?'Removing organization key…':view.busy==='configure'?'Saving replacement credential…':'Saving integration…'}}</p></AcornText></template>
   <IntegrationTestRecovery v-if="!testOpen && view.testUnknown&&view.testRequest" :request="view.testRequest" :reviewed="view.testReviewed" :busy="Boolean(view.busy)" :pending-save="Boolean(view.journal)||view.credentialPending" :editable="editable" :available="testAvailable" :description-id="recoveryDescriptionId" @reviewed="emit('reviewTest',$event)" @resolve="emit('resolveTest')"/>
   <IntegrationReference v-if="view.record" :record="view.record"/>
  </AcornStack></component>
    <template #save-bar>
      <UnsavedChangesFooter v-if="view.mode==='edit'||view.mode==='credential'" placement="drawer" :visible="dirty||saving||Boolean(view.journal)" :form="formId" :busy="saving" :disabled="Boolean(view.busy)||!editable||Boolean(view.journal)||view.credentialPending" :clear-disabled="Boolean(view.busy)||!editable||Boolean(view.journal)||view.credentialPending" :save-label="view.mode==='credential'?'Save API key':undefined" :save-reason="!editable?'Integration settings are read-only in this workspace.':view.journal?'Check the saved integration before saving.':view.busy?'Wait for the current operation to finish.':undefined" :clear-reason="view.busy?'Wait for the current operation to finish.':undefined" :return-focus="heading" @clear="emit('clear')"/>
    </template>
  </DrawerSaveViewport>
  <template v-if="creating && testAvailable" #footer-actions>
    <AcornButton variant="secondary" size="sm"><button type="button" :disabled="Boolean(view.busy)||!editable||Boolean(view.journal)||view.testUnknown" :aria-describedby="view.testUnknown?recoveryDescriptionId:undefined" @click="runTest($event,true)">Save and test</button></AcornButton>
  </template>
  <template v-if="creating" #companion="{ compact }">
    <DrawerCompanionPanel id="integration-connection-test" :open="testOpen" :compact="compact"
      title="Connection test" :return-focus="testReturn" @close="testOpen = false">
      <DrawerRegion>
        <IntegrationConnectionResult v-if="testOpen" :view="view" :editable="editable" :available="testAvailable"
          :description-id="recoveryDescriptionId" @review="emit('reviewTest', $event)" @resolve="emit('resolveTest')">
          <AcornButton v-if="canCheckSavedState" variant="secondary" size="sm"><button type="button" @click="emit('refresh')">{{ canRefreshUnknownTest ? 'Refresh saved settings' : 'Check saved integration' }}</button></AcornButton>
        </IntegrationConnectionResult>
      </DrawerRegion>
    </DrawerCompanionPanel>
  </template>
  </component>
  <template v-if="!creating" #companion="{ compact }">
    <DrawerCompanionPanel id="integration-connection-test" :open="testOpen" :compact="compact"
      title="Connection test" :return-focus="testReturn" @close="testOpen = false">
      <DrawerRegion>
        <IntegrationConnectionResult v-if="testOpen" :view="view" :editable="editable" :available="testAvailable"
          :description-id="recoveryDescriptionId" @review="emit('reviewTest', $event)" @resolve="emit('resolveTest')">
          <AcornButton v-if="canCheckSavedState" variant="secondary" size="sm"><button type="button" @click="emit('refresh')">{{ canRefreshUnknownTest ? 'Refresh saved settings' : 'Check saved integration' }}</button></AcornButton>
        </IntegrationConnectionResult>
      </DrawerRegion>
    </DrawerCompanionPanel>
  </template>
 </DrawerPaneLayout>
 <Teleport to="body">
  <AcornConfirmationDialog :open="removeOpen && showRemove" :final-focus-element="removeMenu?.trigger ?? null" @confirmation-action="decideRemove($event.detail.action==='confirm')">
   <section data-acorn-confirmation-dialog-content class="mcp-leave-dialog">
    <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Remove the {{view.record?.display_name}} organization key?</h2></AcornHeading></header>
    <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm">
     <p data-acorn-confirmation-dialog-message>{{view.record?.display_name}} will use the platform key if one is available. Otherwise, tools that use this integration will become unavailable.</p>
    </AcornText></AcornBox></div>
    <footer class="tool-settings-actions">
     <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton>
     <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Remove key</button></AcornButton>
    </footer>
   </section>
  </AcornConfirmationDialog>
 </Teleport>
</template>
