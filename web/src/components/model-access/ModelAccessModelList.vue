<script setup lang="ts">
import {computed,nextTick,ref} from 'vue';
import {AcornFormField,AcornInput,AcornSearchInput,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import ModelAccessModelsTable from './ModelAccessModelsTable.vue';
import type {ModelAccessTableRow} from './ModelAccessModelsTable.vue';
import SettingsSection from '../settings/SettingsSection.vue';
import {AcornText} from '../AcornTypography';
import {withModelLabels} from '../../lib/model-display';
import type {ModelAccessModel} from '../../lib/model-access.ts';
const props=defineProps<{models:ModelAccessModel[];allowed:string[];query:string;disabled?:boolean}>();
const emit=defineEmits<{query:[value:string];toggle:[id:string,enabled:boolean]}>();
const secondary=(model:ModelAccessModel)=>model.id.startsWith(`${model.provider}/`)?model.id.slice(model.provider.length+1):model.id;
const choices=computed(()=>withModelLabels(props.models.map(model=>({...model,model:model.id,label:model.name}))));
const visible=computed(()=>{const query=props.query.trim().toLowerCase();return choices.value.filter(m=>[m.label,m.name,m.id,secondary(m)].some(v=>v.toLowerCase().includes(query)));});
const search=ref<HTMLInputElement|null>(null),unavailable=computed(()=>props.allowed.filter(id=>!props.models.some(model=>model.id===id)));
function removeUnavailable(id:string,event:MouseEvent){const trigger=event.currentTarget;emit('toggle',id,false);void nextTick(()=>{if(trigger instanceof HTMLElement&&!trigger.isConnected&&document.activeElement===document.body)search.value?.focus({preventScroll:true});});}
const distinguishVision=computed(()=>props.models.some(m=>m.supports_vision)&&props.models.some(m=>!m.supports_vision));
const modelRows = computed<ModelAccessTableRow[]>(() => visible.value.map(model => ({
 id: model.id, label: model.label, provider: model.provider, identifier: secondary(model),
 vision: distinguishVision.value && model.supports_vision, enabled: props.allowed.includes(model.id), disabled: props.disabled,
})));
const unavailableRows = computed<ModelAccessTableRow[]>(() => unavailable.value.map(id => ({
 id, label: id, identifier: id, disabled: props.disabled,
})));
</script>
<template>
 <SettingsSection title="Allowed models" variant="card" :heading-level="3">
  <AcornStack>
   <AcornText v-if="unavailableRows.length" size="sm"><p>Remove models that are no longer available before saving.</p></AcornText>
   <ModelAccessModelsTable v-if="unavailableRows.length" label="Unavailable allowed models" :rows="unavailableRows"
     removal-label="Remove unavailable allowed model" @remove="removeUnavailable" />
   <AcornFormField label="Search models"><AcornSearchInput><AcornInput size="sm"><input ref="search" :disabled="disabled" type="text" role="searchbox" :value="query" @input="$emit('query',($event.target as HTMLInputElement).value)"></AcornInput></AcornSearchInput></AcornFormField>
   <AcornText v-if="!models.length" size="sm"><p>No supported models are available from this provider.</p></AcornText>
   <AcornText v-else-if="!visible.length" size="sm"><p>No models match that search.</p></AcornText>
   <ModelAccessModelsTable v-else label="Allowed models" :rows="modelRows" @toggle="(id, enabled) => emit('toggle', id, enabled)" />
  </AcornStack>
 </SettingsSection>
</template>
