<script setup lang="ts">
import {useId} from 'vue';
import {AcornForm,AcornFormField,AcornInput,AcornTextArea,AcornStack} from '@es-agentflow/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import CreateDialog from '../CreateDialog.vue';
import type {ArtifactIntakeState} from '../../lib/artifacts';
defineProps<{model:ArtifactIntakeState}>();
const emit=defineEmits<{close:[]}>();
const formId=useId();
</script>
<template>
 <CreateDialog open title="New artifact" :form-id="formId" submit-label="Open artifact design chat"
   close-aria-label="Close new artifact" :busy="model.busy" :initial-focus="null" :return-focus="null" @close="emit('close')">
  <AcornStack><AcornForm layout="vertical"><form :id="formId" novalidate @submit.prevent="model.submit()"><AcornStack>
   <AcornInput><AcornFormField label="Name (required)"><input :value="model.label" :disabled="model.busy" name="label" required @input="model.change('label',($event.target as HTMLInputElement).value)" /></AcornFormField></AcornInput>
   <AcornTextArea><AcornFormField label="Description (required)" help-text="Describe the finished result."><textarea :value="model.description" :disabled="model.busy" name="description" rows="4" required @input="model.change('description',($event.target as HTMLTextAreaElement).value)" /></AcornFormField></AcornTextArea>
  </AcornStack></form></AcornForm><AcornText v-if="model.error" role="alert" size="sm"><p>{{model.error}}</p></AcornText></AcornStack>
 </CreateDialog>
</template>
