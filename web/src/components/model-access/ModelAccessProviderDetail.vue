<script setup lang="ts">
import DrawerRegion from "../DrawerRegion.vue";
import DrawerCompanionPanel from "../DrawerCompanionPanel.vue";
import {nextTick,ref,watch} from 'vue';
import {AcornButton,AcornStack,AcornTooltip} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import CollectionDetailDrawer from '../CollectionDetailDrawer.vue';
import type {ModelProviderDraft,ProviderDraftField} from '../../lib/model-access-provider-draft.ts';
import type {ModelAccessModel} from '../../lib/model-access.ts';
import type {ModelProbeView} from '../../lib/model-access-probes.ts';
import type {ModelProviderSaveView} from '../../lib/model-access-provider-save.ts';
import type {ModelRemoveView} from '../../lib/model-access-provider-remove.ts';
import type {ModelAvailabilityView} from '../../lib/model-access-availability.ts';
import ModelAccessPlatformAvailability from './ModelAccessPlatformAvailability.vue';
import ModelAccessRemoveDialog from './ModelAccessRemoveDialog.vue';
import ModelAccessProviderSaveStatus from './ModelAccessProviderSaveStatus.vue';
import ModelAccessProbeStatus from './ModelAccessProbeStatus.vue';
import SettingsSection from '../settings/SettingsSection.vue';
import UnsavedChangesFooter from '../settings/UnsavedChangesFooter.vue';
import DrawerSaveViewport from '../settings/DrawerSaveViewport.vue';
import {toolsActiveElement} from '../../lib/tools-focus';
import ModelAccessCredentials from './ModelAccessCredentials.vue';
import ModelAccessModelList from './ModelAccessModelList.vue';
const props=defineProps<{draft:ModelProviderDraft;models:ModelAccessModel[];probe:ModelProbeView;save:ModelProviderSaveView;dirty:boolean;canClear:boolean;tenantMode:boolean;remove:ModelRemoveView;availability:ModelAvailabilityView;platformModels:ModelAccessModel[];locked:boolean;tenantId?:string|null;returnFocus:HTMLElement|null}>();
const emit=defineEmits<{close:[origin?:HTMLElement];edit:[field:ProviderDraftField,value:string];toggle:[id:string,enabled:boolean];test:[];refresh:[];submit:[];clear:[];reconcile:[];review:[];removeRequest:[];removeConfirm:[];removeCancel:[];removeReconcile:[];platformProvider:[enabled:boolean];platformModel:[id:string,enabled:boolean];removeUnavailable:[id:string];retryAvailability:[];reconcileAvailability:[]}>();
const heading=ref<HTMLHeadingElement|null>(null),removeButton=ref<HTMLButtonElement|null>(null);
const probePane = ref<'test' | 'refresh' | null>(null);
const probeSource = ref<HTMLElement | null>(null);
function runProbe(kind: 'test' | 'refresh', source: HTMLElement) {
  probeSource.value = source;
  probePane.value = kind;
  if (kind === 'test') emit('test');
  else emit('refresh');
}
function providerCheckReturnFocus() {
  const source = probeSource.value;
  return source?.isConnected && !source.matches(':disabled') ? source : heading.value;
}
const saveStatus=ref<InstanceType<typeof ModelAccessProviderSaveStatus>|null>(null);
defineExpose({focusHeading:()=>heading.value?.focus({preventScroll:true})});
let saveOrigin:HTMLElement|null=null;
function submit() {
 saveOrigin=toolsActiveElement();
 emit('submit');
}
watch(()=>[props.save.busy,props.save.error,props.save.uncertain] as const,async ([busy,error,uncertain])=>{
 if(busy||!saveOrigin)return;
 const origin=saveOrigin;saveOrigin=null;
 if(!error&&!uncertain)return;
 await nextTick();
 const active=toolsActiveElement();
 if(active===origin||active===document.body)saveStatus.value?.focusFeedback();
});
</script>
<template>
 <CollectionDetailDrawer label="Model provider details" body-scroll="content" dismiss-label="Close provider details"
   :companion-open="probePane !== null" companion-label="Provider check"
   :initial-focus="heading" :return-focus="returnFocus" @close="emit('close', $event)" @close-companion="probePane = null">
  <template #heading>
   <AcornHeading size="sm"><h2 ref="heading" data-acorn-drawer-title tabindex="-1">{{draft.name}} Provider</h2></AcornHeading>
  </template>
  <DrawerSaveViewport label="Provider settings">
  <DrawerRegion><AcornStack>
   <slot name="feedback" />
   <AcornText v-if="tenantId" size="sm" tone="secondary"><p>Tenant: {{tenantId}}</p></AcornText>
   <template v-if="tenantMode">
   <AcornTooltip v-if="tenantMode&&draft.saved"><AcornButton variant="destructive" size="sm"><button ref="removeButton" type="button" :disabled="!remove.available&&!remove.unsupported" :aria-disabled="remove.unsupported ? 'true' : undefined" @click="$emit('removeRequest')">Remove Provider</button></AcornButton><template #content><span>{{remove.unsupported ? 'Provider removal is unavailable in this workspace.' : ''}}</span></template></AcornTooltip>

   <AcornText v-if="remove.error" size="sm" role="alert"><p>{{remove.error}}</p></AcornText>
   <AcornText v-if="remove.status" size="sm" role="status"><p>{{remove.status}}</p></AcornText>
   <AcornButton v-if="remove.uncertain" variant="secondary" size="sm"><button type="button" :disabled="remove.busy" @click="$emit('removeReconcile')">Check saved provider</button></AcornButton>
   <SettingsSection title="Provider credentials" variant="card" :heading-level="3">
    <AcornStack>
     <ModelAccessCredentials :draft="draft" :disabled="locked||save.busy||save.uncertain||remove.busy||remove.uncertain" @edit="(field,value)=>$emit('edit',field,value)"/>
     <ModelAccessProbeStatus part="actions" :probe="probe" :provider="draft.provider" :models="models"
       @test="runProbe('test', $event)" @refresh="runProbe('refresh', $event)" />
    </AcornStack>
   </SettingsSection>
   <ModelAccessModelList :models="models" :allowed="draft.allowed" :query="draft.query" :disabled="locked||save.busy||save.uncertain||remove.busy||remove.uncertain" @query="$emit('edit','query',$event)" @toggle="(id,enabled)=>$emit('toggle',id,enabled)"/>
   <ModelAccessProviderSaveStatus ref="saveStatus" :save="save" @reconcile="$emit('reconcile')" @review="$emit('review')"/>
   </template>
   <ModelAccessPlatformAvailability v-else :provider="draft.provider" :name="draft.name" :models="platformModels" :state="availability" :query="draft.query" @query="$emit('edit','query',$event)" @provider="$emit('platformProvider',$event)" @model="(id,enabled)=>$emit('platformModel',id,enabled)" @remove-unsupported="$emit('removeUnavailable',$event)" @retry="$emit('retryAvailability')" @reconcile="$emit('reconcileAvailability')"/>
  </AcornStack></DrawerRegion>
  <ModelAccessRemoveDialog :remove="remove" :return-to="draft.saved?removeButton:heading" @confirm="$emit('removeConfirm')" @cancel="$emit('removeCancel')"/>
  <slot name="leave-dialog" />
  <template #save-bar>
  <UnsavedChangesFooter v-if="tenantMode" placement="drawer" role="region" aria-label="Provider changes" :visible="dirty||save.busy||save.uncertain"
    :busy="save.busy" :disabled="!save.canSave" :clear-disabled="!canClear" :return-focus="heading"
    :save-reason="save.unavailable ? 'Provider saving is unavailable in this workspace.' : save.issues[0]"
    @clear="$emit('clear')" @save="submit" />
  </template>
  </DrawerSaveViewport>
  <template #companion="{ compact }">
    <DrawerCompanionPanel id="provider-check" :open="probePane !== null" :compact="compact"
      :title="probePane === 'refresh' ? 'Model discovery' : 'Key test'"
      :return-focus="providerCheckReturnFocus"
      @close="probePane = null">
      <DrawerRegion>
        <ModelAccessProbeStatus part="result" :probe="probe" :provider="draft.provider" :models="models" />
      </DrawerRegion>
    </DrawerCompanionPanel>
  </template>
 </CollectionDetailDrawer>
</template>
