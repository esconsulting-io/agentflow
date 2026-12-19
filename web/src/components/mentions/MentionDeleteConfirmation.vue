<script setup lang="ts">
import { nextTick, ref } from 'vue';
import { AcornBox, AcornButton, AcornConfirmationDialog, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import type { MentionDeleteTarget } from '../../lib/mentions-delete';
defineProps<{ target: MentionDeleteTarget; returnTarget: HTMLElement | null }>();
const emit=defineEmits<{ decision:[confirmed:boolean] }>();
const open=ref(true);
async function decide(confirmed:boolean){
  if(!open.value)return;
  open.value=false;await nextTick();emit('decision',confirmed);
}
</script>
<template><Teleport to="body"><AcornConfirmationDialog :open="open" :final-focus-element="returnTarget" @confirmation-action="decide($event.detail.action==='confirm')">
  <section data-acorn-confirmation-dialog-content>
    <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Delete “{{ target.label }}”?</h2></AcornHeading></header>
    <div data-acorn-confirmation-dialog-body><AcornBox><AcornStack>
      <AcornText size="sm"><p data-acorn-confirmation-dialog-message>This permanently deletes the mention definition. This cannot be undone.</p></AcornText>
      <AcornText v-if="target.discardsDraft" size="sm"><p>Your unsaved changes will also be discarded.</p></AcornText>
    </AcornStack></AcornBox></div>
    <footer><AcornStack direction="inline"><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton><AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Delete mention</button></AcornButton></AcornStack></footer>
  </section>
</AcornConfirmationDialog></Teleport></template>
