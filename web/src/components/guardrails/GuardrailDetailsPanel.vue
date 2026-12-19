<script setup lang="ts">
import DrawerRegion from "../DrawerRegion.vue";
import DrawerSaveViewport from '../settings/DrawerSaveViewport.vue';
import UnsavedChangesFooter from '../settings/UnsavedChangesFooter.vue';
import { computed, nextTick, ref } from 'vue';
import GuardrailDetailsOverview from './GuardrailDetailsOverview.vue';
import ResourceDetailSurface from '../ResourceDetailSurface.vue';
import type { GuardrailRecord } from '../../lib/guardrails';
import SettingsSection from '../settings/SettingsSection.vue';
import {AcornButton,AcornForm,AcornInformationList,AcornStack,AcornTooltip} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import GuardrailConfiguration from './GuardrailConfiguration.vue';
import type {GuardrailsController} from '../../composables/useGuardrailsWorkspace';
const props = defineProps<{
  controller?: GuardrailsController;
  record?: GuardrailRecord | null;
  title?: string;
  assignment?: { drawerId: string; returnFocus?: HTMLElement | null };
}>();
const emit = defineEmits<{ close: [] }>();
const saved = computed(() => props.controller?.selected ?? props.record);
const heading=ref<HTMLHeadingElement|null>(null),editButton=ref<HTMLButtonElement|null>(null);defineExpose({focusHeading:()=>heading.value?.focus({preventScroll:true})});
async function finishEditing(){props.controller?.finishEditing();await nextTick();await new Promise<void>(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve())));if(editButton.value&&!editButton.value.disabled)editButton.value.focus({preventScroll:true});else heading.value?.focus({preventScroll:true});}
</script>
<template>
 <ResourceDetailSurface resource="guardrails" :id="assignment?.drawerId" :presentation="assignment ? 'modal' : 'companion'"
   :label="assignment ? title + ' details' : 'Guardrail details'"
   :dismiss-label="assignment ? 'Close resource details' : 'Close guardrail details'"
   body-scroll="content" :initial-focus="heading" :return-focus="assignment?.returnFocus"
   @close="controller ? controller.close() : emit('close')">
  <template #heading="{ nativeSlot }">
    <AcornHeading :slot="nativeSlot" size="sm"><h2 ref="heading" data-guardrail-heading data-acorn-drawer-title tabindex="-1">{{ controller?.selected?.label ?? title }}</h2></AcornHeading>
  </template>
  <template v-if="controller?.entry" #actions="{ nativeSlot }">
    <AcornTooltip :slot="nativeSlot" v-if="!controller.entry.editing&&!controller.readOnly"><AcornButton variant="secondary" size="sm"><button ref="editButton" type="button" :disabled="!controller.canEdit" @click="controller.startEditing">Edit configuration</button></AcornButton><template #content><span>{{ controller.unsupported?'This configuration schema is not supported by the editor.':controller.host?.canManageTenant!==true?'Tenant admin permission required to edit.':!controller.host?.update?'Updating guardrails is unavailable.':'Edit configuration.' }}</span></template></AcornTooltip>
    <AcornButton :slot="nativeSlot" v-else-if="controller.entry.editing" variant="secondary" size="sm"><button type="button" @click="finishEditing">Done editing</button></AcornButton>
  </template>
  <DrawerSaveViewport v-if="saved" class="guardrail-detail-viewport" :floating="Boolean(controller)">
   <DrawerRegion v-if="controller?.selected && controller.entry?.editing && !controller.readOnly">
    <AcornStack gap="--acorn-space-lg">
      <AcornText v-if="!controller.readOnly&&controller.host?.canManageTenant!==true" size="sm"><p>Tenant admin permission required to edit.</p></AcornText>
     <SettingsSection title="Configuration" variant="card" :heading-level="3">
      <template v-if="controller.unsupported"><AcornText size="sm"><p>This guardrail uses an unsupported configuration schema.</p></AcornText><AcornInformationList separators="none" value-width="full"><dl><div v-for="(value,key) in controller.selected.config" :key="key"><dt><span class="information-term"><AppIcon name="area.configuration" />{{ (controller.selected.config_schema.properties as Record<string,{title?:string}>)[key]?.title??key }}</span></dt><dd>{{ typeof value==='object'?JSON.stringify(value):String(value) }}</dd></div></dl></AcornInformationList></template>
      <AcornForm v-else layout="horizontal" control-size="md" class="settings-field-layout">
       <form data-acorn-settings-widths @submit.prevent>
        <GuardrailConfiguration :key="controller.selected.id" :record="controller.selected" :draft="controller.entry.draft" :revision="controller.entry.revision" :editing="true" :disabled="!controller.canEdit" :models="controller.models" :errors="controller.validation" @change="controller.change" />
       </form>
      </AcornForm>
      <AcornText v-if="controller.entry.error" size="sm" role="alert"><p>{{ controller.entry.error }}</p></AcornText>
      <template v-if="!controller.unsupported || controller.entry.status === 'unconfirmed'" #trailing-actions>
        <AcornTooltip v-if="!controller.unsupported">
          <AcornButton variant="secondary" size="sm">
            <button type="button" :disabled="!controller.canReset" @click="controller.reset">Reset to default</button>
          </AcornButton>
          <template #content><span>{{ controller.locked?'Wait for saved-state confirmation.':!controller.canReset?'Already using defaults.':'Restore default configuration values.' }}</span></template>
        </AcornTooltip>
        <AcornButton v-if="controller.entry.status==='unconfirmed'" variant="secondary" size="sm">
          <button type="button" @click="controller.check(controller.selected.id)">Check saved state</button>
        </AcornButton>
      </template>
     </SettingsSection>
    </AcornStack>
   </DrawerRegion>
   <GuardrailDetailsOverview v-else :record="saved" :models="controller?.models" :revision="controller?.entry?.revision"
     :catalog-draft="controller?.entry?.draft" :disabled="controller ? !controller.canEdit : false">
    <template #notice><AcornText v-if="controller && !controller.readOnly && controller.host?.canManageTenant!==true" size="sm"><p>Tenant admin permission required to edit.</p></AcornText></template>
    <template v-if="controller?.selected && controller.entry" #configuration-status>
      <AcornText v-if="controller.entry.error" size="sm" role="alert"><p>{{ controller.entry.error }}</p></AcornText>
      <AcornButton v-if="controller.entry.status==='unconfirmed'" variant="secondary" size="sm"><button type="button" @click="controller.check(controller.selected.id)">Check saved state</button></AcornButton>
    </template>
   </GuardrailDetailsOverview>
    <template v-if="controller?.entry" #save-bar>
      <UnsavedChangesFooter placement="drawer" clear-label="Clear changes" data-guardrail-footer :visible="controller.dirty || controller.locked"
     :busy="controller.entry.status === 'saving'" :disabled="!controller.canSave" :clear-disabled="!controller.canEdit"
     :return-focus="heading" :save-reason="Object.values(controller.validation)[0]" @clear="controller.clear()" @save="controller.save()" />
    </template>
  </DrawerSaveViewport>
  <slot v-else name="fallback" />
 </ResourceDetailSurface>
</template>
<style scoped>.guardrail-detail-viewport { flex: 1; }</style>
