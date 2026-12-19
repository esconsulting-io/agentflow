<script setup lang="ts">
import { holdStartupWhile } from "../../composables/startup-readiness";
import {computed,onBeforeUnmount,onMounted,ref,watch} from 'vue';
import {AcornBox,AcornText,AcornConfigurationForm,AcornButton,AcornConfirmationDialog,AcornContentSection,AcornHeading,AcornInformationList} from '@esconsulting-io/acorn-ui-vue';
import type {AcornConfigurationFormRef,ConfigurationChangeDetail,ConfigurationFormConfiguration} from '@esconsulting-io/acorn-ui-vue';
import ConfigurationForm from '../ConfigurationForm.vue';
import SettingsSection from '../settings/SettingsSection.vue';
import SettingsFormPage from '../settings/SettingsFormPage.vue';
import UnsavedChangesFooter from '../settings/UnsavedChangesFooter.vue';
import { toolsActiveElement } from '../../lib/tools-focus';
import {createPersonalContext,personalFields} from '../../lib/personal-context';
import type {PersonalRepository} from '../../lib/personal-context';
const props=defineProps<{repository:PersonalRepository;title:string;headingId:string}>(),revision=ref(0);
const controller=createPersonalContext(props.repository,()=>revision.value++);
const state=computed(()=>{void revision.value;return {...controller.state,draft:{...controller.state.draft}};});
const dirty=computed(()=>{void revision.value;return controller.dirty;}),blocked=computed(()=>{void revision.value;return controller.blocked;});
const leaveOpen = ref(false);
const signOutPrompt = ref(false);
const leaveFocus = ref<HTMLElement | null>(null);
let finish: ((discard: boolean) => void) | undefined;
const labels = {nickname:'Nickname',role:'Role',location:'Location',about_user:'Additional context'} as const;
const initialValues = {...controller.state.draft};
const configuration: ConfigurationFormConfiguration = {
 fields: [
  {key:'nickname',label:labels.nickname,kind:'text',placeholder:'e.g. Alex'},
  {key:'role',label:labels.role,kind:'text',placeholder:'e.g. Designer'},
  {key:'location',label:labels.location,kind:'text',placeholder:'e.g. Toronto'},
  {key:'about_user',label:labels.about_user,kind:'multiline',fieldLayout:'vertical',width:'full',
   placeholder:'Share what you work on or how you like to work.'},
 ],
 values: initialValues,
 defaults: initialValues,
};
const form = ref<AcornConfigurationFormRef|null>(null);
let initializedForm: NonNullable<AcornConfigurationFormRef['element']>|null = null;
watch([form, () => state.value.draft], ([instance, draft]) => {
 const element = instance?.element ?? null;
 if (element) {
  const {values} = element;
  if (personalFields.some(key => values[key] !== draft[key])) element.acceptValues(draft);
 }
 initializedForm = element;
}, {flush:'post'});
const comparison = computed(() => {
 const {baseline,phase} = state.value;
 if (!baseline || phase !== 'conflict') return [];
 return personalFields.map(key => ({label:labels[key],value:baseline[key]}));
});
const saving = computed(() => state.value.phase === 'saving');
const uncertain = computed(() => state.value.phase === 'uncertain');
const footerVisible = computed(() => dirty.value || blocked.value);
const saveDisabled = computed(() => !dirty.value || blocked.value || state.value.reading);
const clearDisabled = computed(() => blocked.value || state.value.reading);
const recoveryReason = computed(() => uncertain.value ? 'Check the saved state to continue.' : undefined);
function headingElement() { return document.getElementById(props.headingId); }
function firstField() { return form.value?.element?.querySelector<HTMLInputElement>('input') ?? null; }
function edit({values}: ConfigurationChangeDetail) {
 if (!initializedForm || form.value?.element !== initializedForm) return;
 for (const key of personalFields) {
  const value = values[key];
  if (typeof value === 'string' && value !== controller.state.draft[key]) controller.edit(key,value);
 }
}
async function requestWorkspaceLeave(action: () => void | Promise<void>, signOut = false) {
 if (leaveOpen.value || (!signOut && blocked.value)) return false;
 if (dirty.value || blocked.value) {
  signOutPrompt.value = signOut;
  const active = toolsActiveElement();
  leaveFocus.value = active instanceof HTMLElement && active !== document.body ? active : headingElement();
  leaveOpen.value = true;
  const discard = await new Promise<boolean>(resolve => { finish = resolve; });
  if (!discard) return false;
 }
 if (signOut) {
  controller.retire();
  revision.value++;
 }
 await action();
 return true;
}
function decide(discard: boolean) {
 const resolve = finish;
 finish = undefined;
 leaveOpen.value = false;
 resolve?.(discard);
}
function beforeUnload(event:BeforeUnloadEvent){if(controller.dirty||controller.blocked){event.preventDefault();event.returnValue='';}}
onMounted(()=>{void controller.load();window.addEventListener('beforeunload',beforeUnload);});
onBeforeUnmount(()=>{window.removeEventListener('beforeunload',beforeUnload);controller.retire();decide(false);});
defineExpose({requestWorkspaceLeave,requiresLeaveGuard:footerVisible,contextBlocked:blocked});
holdStartupWhile(() => state.value.phase === "loading");
</script>
<template>
 <SettingsFormPage variant="constrained" :page="{ title, headingId }">
  <ConfigurationForm class="settings-field-layout" label="About You" autocomplete="off"
    :loading="state.phase === 'loading' ? 'Loading your personal context…' : undefined" :error="state.message">
   <AcornContentSection v-if="state.baseline" body-surface="framed">
    <AcornBox>
     <div data-acorn-settings-card>
      <AcornConfigurationForm ref="form" :configuration="configuration" layout="sectioned" @configuration-change="edit" />
     </div>
    </AcornBox>
   </AcornContentSection>
   <template #comparison>
    <SettingsSection v-if="comparison.length" title="Current saved context" variant="form">
     <AcornInformationList>
      <dl aria-label="Current saved context">
       <div v-for="{label,value} in comparison" :key="label"><dt>{{ label }}</dt><dd>{{ value || 'Empty' }}</dd></div>
      </dl>
     </AcornInformationList>
    </SettingsSection>
   </template>
   <template v-if="(state.phase === 'error' && !state.baseline) || uncertain" #recovery>
    <AcornButton v-if="uncertain" variant="secondary">
     <button type="button" :disabled="state.reading" @click="controller.check()">Check saved state</button>
    </AcornButton>
    <AcornButton v-else variant="secondary"><button type="button" @click="controller.load()">Retry loading</button></AcornButton>
   </template>
  </ConfigurationForm>
  <template #footer="{ restoreFocus }">
   <UnsavedChangesFooter placement="page" :visible="footerVisible" :busy="saving" :disabled="saveDisabled"
     :clear-disabled="clearDisabled" :save-reason="recoveryReason" :clear-reason="recoveryReason"
     save-label="Save personal context"
     :return-focus="() => restoreFocus(firstField(), headingElement())"
     @save="controller.save()" @clear="controller.clear()" />
  </template>
 </SettingsFormPage>
 <Teleport to="body">
  <AcornConfirmationDialog :open="leaveOpen" :final-focus-element="leaveFocus"
    @confirmation-action="decide($event.detail.action === 'confirm')">
   <section data-acorn-confirmation-dialog-content>
    <header>
     <AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>{{ signOutPrompt ? 'Sign out' : 'Discard unsaved changes?' }}</h2></AcornHeading>
    </header>
    <div data-acorn-confirmation-dialog-body>
     <AcornBox>
      <AcornText>
       <p data-acorn-confirmation-dialog-message>
        Your unsaved changes will be discarded.
        <template v-if="signOutPrompt && blocked">A save you already started may still finish.</template>
       </p>
      </AcornText>
     </AcornBox>
    </div>
    <footer>
     <AcornButton variant="secondary">
      <button type="button" data-acorn-confirmation-dialog-cancel>{{ signOutPrompt ? 'Stay signed in' : 'Keep editing' }}</button>
     </AcornButton>
     <AcornButton :variant="signOutPrompt ? 'primary' : 'destructive'">
      <button type="button" data-acorn-confirmation-dialog-confirm>{{ signOutPrompt ? 'Sign out' : 'Discard changes' }}</button>
     </AcornButton>
    </footer>
   </section>
  </AcornConfirmationDialog>
 </Teleport>
</template>
