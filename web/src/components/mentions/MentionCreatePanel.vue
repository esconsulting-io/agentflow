<script setup lang="ts">
import {computed,ref,useId} from 'vue';
import {AcornButton,AcornForm,AcornStack,AcornTooltip} from '@esconsulting-io/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import CreateDrawer from '../CreateDrawer.vue';
import MentionDraftFields from './MentionDraftFields.vue';
import type {MentionCreation,MentionCreateView} from '../../lib/mentions-create';
const props=defineProps<{state:MentionCreateView;controller:MentionCreation;returnFocus:HTMLElement|null}>();
const emit=defineEmits<{close:[]}>();
const drawer=ref<InstanceType<typeof CreateDrawer>|null>(null),id=useId();
const reason=computed(()=>props.controller.locked?'Check the original creation before trying again.':props.controller.reason||'Complete the name, identifier and at least one valid choice.');
function focusHeading(){drawer.value?.focusHeading();}
function check(){focusHeading();void props.controller.check();}
defineExpose({focusHeading});
</script>
<template><CreateDrawer ref="drawer" data-mention-create open title="New mention" :heading-id="`${id}-heading`"
  :form-id="`${id}-form`" submit-label="Create mention" :submit-visible="false" close-aria-label="Close create mention"
  :close-disabled="controller.locked" :initial-focus="null" :return-focus="returnFocus" @close="emit('close')">
  <AcornStack>
    <AcornForm layout="vertical"><form :id="`${id}-form`" @submit.prevent="controller.submit"><fieldset class="mention-create-fields" :disabled="controller.locked"><legend class="sr-only">Manual mention definition</legend>
      <MentionDraftFields :draft="state.draft" :baseline="state.baseline" :revision="state.revision" creating @change="controller.change" />
    </fieldset></form></AcornForm>
    <AcornStack v-if="state.phase!=='idle'">
      <AcornText size="sm" :role="controller.busy?'status':'alert'"><p>{{ state.message }}</p></AcornText>
      <AcornButton v-if="state.phase==='unconfirmed'" variant="secondary" size="sm"><button type="button" @click="check">Check creation</button></AcornButton>
    </AcornStack>
  </AcornStack>
  <template #footer-actions>
    <AcornTooltip><AcornButton variant="primary" size="sm" :loading="controller.busy"><button type="submit" :form="`${id}-form`" :aria-disabled="!controller.canCreate?'true':undefined" @click="!controller.canCreate&&$event.preventDefault()">Create mention</button></AcornButton><template #content><span>{{ !controller.canCreate?reason:'' }}</span></template></AcornTooltip>
  </template>
</CreateDrawer></template>
<style scoped>
.mention-create-fields {border:0;margin:0;padding:0;min-inline-size:0;}
</style>
