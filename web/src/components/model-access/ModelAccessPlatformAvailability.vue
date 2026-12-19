<script setup lang="ts">
import {computed,useId} from 'vue';
import {AcornFormField,AcornInput,AcornSearchInput,AcornStack,AcornSwitch} from '@esconsulting-io/acorn-ui-vue';
import {withModelLabels} from '../../lib/model-display';
import {AcornText} from '../AcornTypography';
import {modelUnavailabilityReason} from '../../lib/model-access.ts';
import type {ModelAccessModel} from '../../lib/model-access.ts';
import {platformChatEligible} from '../../lib/model-access-availability.ts';
import type {ModelAvailabilityView} from '../../lib/model-access-availability.ts';
import ModelAccessModelsTable from './ModelAccessModelsTable.vue';
import type {ModelAccessTableRow} from './ModelAccessModelsTable.vue';
import SettingsSection from '../settings/SettingsSection.vue';
import ModelAccessAvailabilityStatus from './ModelAccessAvailabilityStatus.vue';
const props=defineProps<{provider:string;name:string;models:ModelAccessModel[];state:ModelAvailabilityView;query:string}>();
defineEmits<{provider:[enabled:boolean];model:[id:string,enabled:boolean];query:[value:string];removeUnsupported:[id:string];retry:[];reconcile:[]}>();
const providerControlId=useId();
const providerOn=computed(()=>!props.state.disabledProviders.includes(props.provider));
const choices=computed(()=>withModelLabels(props.models.filter(m=>m.provider===props.provider)
 .map(model=>({...model,model:model.id,label:model.name}))).sort((a,b)=>a.label.localeCompare(b.label)));
const secondary=(model:ModelAccessModel)=>model.id.startsWith(`${model.provider}/`)?model.id.slice(model.provider.length+1):model.id;
const distinguishVision=computed(()=>choices.value.some(m=>m.supports_vision)&&choices.value.some(m=>!m.supports_vision));
const visible=computed(()=>{const query=props.query.trim().toLowerCase();return choices.value.filter(m=>[m.label,m.name,m.id,secondary(m)].some(text=>text.toLowerCase().includes(query)));});
const reason=(model:ModelAccessModel)=>modelUnavailabilityReason(model);
const hasUnavailableModels = computed(() => choices.value.some(model => !platformChatEligible(model)));
const showFeedback = computed(() => {
 const state = props.state;
 return state.busy || state.dirty || state.error || state.status || state.uncertain;
});
const modelRows = computed<ModelAccessTableRow[]>(() => visible.value.map(model => {
 const eligible = platformChatEligible(model);
 return {
  id: model.id, label: model.label, provider: model.provider, identifier: secondary(model),
  vision: distinguishVision.value && model.supports_vision, reason: eligible ? undefined : reason(model),
  enabled: providerOn.value && eligible && props.state.selected.includes(model.id),
  disabled: !props.state.canEdit || !providerOn.value || !eligible,
 };
}));
const unavailableRows = computed<ModelAccessTableRow[]>(() => props.state.unsupported.map(item => ({
 id: item.id, label: item.id, identifier: item.id, reason: item.reason, disabled: !props.state.canEdit,
})));
</script>
<template>
 <AcornStack>
  <SettingsSection title="Provider access" variant="card" :heading-level="3">
   <AcornStack>
    <div class="provider-access-row">
     <AcornText size="md"><label :for="providerControlId">Platform access for all chat models</label></AcornText>
     <AcornSwitch size="sm">
      <input :id="providerControlId" type="checkbox" role="switch" :aria-label="`${name} platform access for all chat models`"
        :aria-describedby="state.available === false ? `platform-provider-${provider}-unavailable` : undefined"
        :checked="providerOn" :disabled="!state.canEdit" @change="$emit('provider', ($event.target as HTMLInputElement).checked)">
     </AcornSwitch>
    </div>
    <AcornText v-if="state.available===false" size="sm"><p :id="`platform-provider-${provider}-unavailable`">Platform availability changes are unavailable in this workspace.</p></AcornText>
    <ModelAccessAvailabilityStatus v-if="showFeedback" :state="state" @retry="$emit('retry')" @reconcile="$emit('reconcile')"/>
   </AcornStack>
  </SettingsSection>
  <SettingsSection v-if="unavailableRows.length" title="Unavailable saved selections" variant="card" :heading-level="3">
   <ModelAccessModelsTable label="Unavailable saved selections" :rows="unavailableRows" show-availability
     removal-label="Remove unavailable selection" @remove="$emit('removeUnsupported', $event)" />
  </SettingsSection>
  <SettingsSection title="Platform chat models" variant="card" :heading-level="3"><AcornStack>
   <AcornFormField label="Search models"><AcornSearchInput><AcornInput size="sm"><input type="text" role="searchbox" :value="query" @input="$emit('query',($event.target as HTMLInputElement).value)"></AcornInput></AcornSearchInput></AcornFormField>
   <AcornText v-if="!choices.length" size="sm"><p>No supported chat models are available from this provider.</p></AcornText><AcornText v-else-if="!visible.length" size="sm"><p>No models match that search.</p></AcornText>
   <ModelAccessModelsTable v-else label="Platform chat models" :rows="modelRows" :show-availability="hasUnavailableModels" @toggle="(id, enabled) => $emit('model', id, enabled)" />
  </AcornStack></SettingsSection>
 </AcornStack>
</template>
<style scoped>
.provider-access-row {
 display: grid;
 grid-template-columns: minmax(0, 1fr) auto;
 align-items: center;
 gap: var(--acorn-space-md);
}
</style>
