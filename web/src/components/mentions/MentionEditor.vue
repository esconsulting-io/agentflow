<script setup lang="ts">
import DrawerDeleteMenu from '../DrawerDeleteMenu.vue';
import DrawerSaveViewport from '../settings/DrawerSaveViewport.vue';
import UnsavedChangesFooter from '../settings/UnsavedChangesFooter.vue';
import { computed, nextTick, onMounted, ref, useId } from 'vue';
import { AcornBox, AcornButton, AcornForm, AcornInformationList, AcornPanel, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import type { MentionEditView, MentionMutations } from '../../lib/mentions-mutations';
import { buildMentionDraft, isStaticMentionDraft, mentionColors, mentionDraftErrors, mentionIcons } from '../../lib/mentions-draft';
import { mentionDrawerSummary } from '../../lib/mentions-preview';
import MentionDraftFields from './MentionDraftFields.vue';
import MentionDeleteConfirmation from './MentionDeleteConfirmation.vue';
import type { MentionDeletion } from '../../lib/mentions-delete';
const props = defineProps<{ state: MentionEditView; controller: MentionMutations; deletion?: MentionDeletion }>();
const emit = defineEmits<{ cancel: [] }>();
const baseline = computed(() => props.state.baselineDraft), draft = computed(() => props.state.draft), record = computed(() => props.state.baseline);
const heading = ref<HTMLHeadingElement | null>(null), id = useId();
const deleteMenu=ref<InstanceType<typeof DrawerDeleteMenu>|null>(null);
const deleteState=computed(()=>props.deletion?.view);
const deleteDisabledReason = computed(() => props.deletion?.locked && deleteState.value?.phase !== 'confirm'
  ? deleteState.value?.message || 'Check the saved state before deleting this mention.' : undefined);
const dirty = computed(() => props.controller.dirty);
const errors = computed(() => mentionDraftErrors(draft.value));
const saveReason = computed(() => props.controller.locked ? 'Check the saved state before making another change.' : Object.values(errors.value)[0] || (!props.controller.writeAvailable ? props.controller.writeReason??'Saving is unavailable in this workspace.' : ''));
const savedDraft = computed(() => props.state.saved ? buildMentionDraft(props.state.saved) : null);
const savedIconLabel = computed(() => mentionIcons.find(option => option.value === props.state.saved?.icon)?.label || props.state.saved?.icon);
const savedColorLabel = computed(() => mentionColors.find(option => option.value === props.state.saved?.iconColor)?.label || props.state.saved?.iconColor);
function focusHeading() { heading.value?.focus({ preventScroll: true }); }
function checkSaved() { focusHeading(); void props.controller.check(); }
function continueEditing() { focusHeading(); props.controller.continueEditing(); }
function checkDeletion() { focusHeading();void props.deletion?.check(); }
async function decideDelete(confirmed:boolean) {
  if(confirmed){void props.deletion?.confirm();return;}
  props.deletion?.cancel();await nextTick();
  let active:Element|null=document.activeElement;while(active?.shadowRoot?.activeElement)active=active.shadowRoot.activeElement;
  if(active===document.body || active instanceof HTMLElement && active.closest('acorn-confirmation-dialog')) deleteMenu.value?.trigger?.focus({preventScroll:true});
}
onMounted(focusHeading);
defineExpose({ focusHeading });
</script>
<template>
  <AcornPanel body-scroll="content" label="Mention type editor" dismiss-action="close" dismiss-label="Close mention editor" @panel-dismiss-request="emit('cancel')">
    <AcornHeading slot="header" size="sm"><h2 ref="heading" tabindex="-1"><AppIcon name="page.mentions" data-acorn-heading-icon /><span>Edit {{ record.label || record.key }}</span></h2></AcornHeading>
    <DrawerDeleteMenu v-if="deletion?.eligible(record)" ref="deleteMenu" slot="actions" label="Delete mention"
      :disabled-reason="deleteDisabledReason" @select="deletion?.open(record, dirty)" />
  <DrawerSaveViewport>
    <AcornBox><AcornForm layout="vertical" control-size="sm"><form :id="`${id}-form`" @submit.prevent="controller.save"><fieldset class="mention-editor-fields" :disabled="controller.locked"><legend class="sr-only">Mention definition</legend><AcornStack>
      <MentionDraftFields :draft="draft" :baseline="baseline" :revision="state.revision" @change="controller.change" />
    </AcornStack></fieldset></form></AcornForm>
      <AcornStack v-if="state.phase !== 'idle'" class="mention-save-recovery">
        <AcornText size="sm" :role="controller.busy ? 'status' : 'alert'"><p>{{ state.message }}</p></AcornText>
        <AcornButton v-if="['partial','unconfirmed'].includes(state.phase)" variant="secondary" size="sm"><button type="button" @click="checkSaved">Check saved state</button></AcornButton>
        <template v-if="state.phase === 'different' && state.saved">
          <AcornInformationList><dl>
            <div><dt>Saved name</dt><dd>{{ state.saved.label }}</dd></div>
            <div><dt>Saved description</dt><dd>{{ state.saved.description || 'No description provided.' }}</dd></div>
            <div><dt>Saved trigger</dt><dd>{{ state.saved.trigger }}</dd></div>
            <div><dt>Saved icon</dt><dd>{{ savedIconLabel }}</dd></div>
            <div><dt>Saved icon color</dt><dd>{{ savedColorLabel }}</dd></div>
            <div><dt>Saved click action</dt><dd>{{ mentionDrawerSummary(state.saved) }}</dd></div>
            <div v-if="savedDraft?.clickAction === 'url_template'"><dt>Saved link</dt><dd>{{ savedDraft.clickUrlTemplate }}</dd></div>
            <template v-if="savedDraft && isStaticMentionDraft(savedDraft)"><div v-for="(choice,index) in savedDraft.choices" :key="choice.id"><dt>Saved choice {{ index + 1 }}</dt><dd>{{ choice.name || 'Unnamed choice' }}{{ choice.subtitle ? ` · ${choice.subtitle}` : '' }}</dd></div></template>
          </dl></AcornInformationList>
          <div class="mention-editor-actions"><AcornButton variant="secondary" size="sm"><button type="button" @click="continueEditing">Continue editing</button></AcornButton><AcornButton variant="primary" size="sm"><button type="button" @click="controller.useSaved">Use saved values</button></AcornButton></div>
        </template>
      </AcornStack>
      <AcornStack v-if="deleteState && deleteState.phase!=='confirm'" class="mention-save-recovery">
        <AcornText size="sm" :role="deletion?.busy ? 'status' : 'alert'"><p>{{ deleteState.message }}</p></AcornText>
        <AcornButton v-if="deleteState.phase==='unconfirmed'" variant="secondary" size="sm"><button type="button" @click="checkDeletion">Check deletion</button></AcornButton>
      </AcornStack>
    </AcornBox>
    <template #save-bar>
      <UnsavedChangesFooter placement="drawer" :visible="dirty || controller.locked && !deletion?.locked"
        :form="`${id}-form`" :busy="controller.busy" :disabled="!controller.canSave" :clear-disabled="controller.locked"
        :return-focus="heading" :save-reason="saveReason" @clear="controller.clear()" />
    </template>
  </DrawerSaveViewport>
  </AcornPanel>
  <MentionDeleteConfirmation v-if="deleteState?.phase==='confirm'" :target="deleteState.target" :return-target="deleteMenu?.trigger ?? null" @decision="decideDelete" />
</template>
<style scoped>
.mention-editor-actions { display: flex; flex-wrap: wrap; gap: var(--acorn-space-sm); margin-inline-start: auto; }
.mention-editor-fields { border: 0; margin: 0; padding: 0; min-inline-size: 0; }
.mention-save-recovery { margin-block-start: var(--acorn-space-md); }
</style>
