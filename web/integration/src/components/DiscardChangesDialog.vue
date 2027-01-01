<script setup lang="ts">
import { ref } from 'vue';
import { AcornBox, AcornButton, AcornConfirmationDialog } from '@es-agentflow/acorn-ui-vue';
import { AcornHeading, AcornText } from './AcornTypography.js';

const props = defineProps<{ open: boolean; title: string; message: string; returnFocus: HTMLElement | null }>();
const emit = defineEmits<{ decide: [discard: boolean] }>();
const keepEditing = ref<HTMLButtonElement | null>(null);

function focusKeepEditing(event: FocusEvent) {
  const content = event.currentTarget;
  requestAnimationFrame(() => {
    if (props.open && document.activeElement === content) keepEditing.value?.focus({ preventScroll: true });
  });
}
</script>

<template>
  <AcornConfirmationDialog :open="open" :final-focus-element="returnFocus" hide-header-close
    @confirmation-action="emit('decide', $event.detail.action === 'confirm')">
    <section data-acorn-confirmation-dialog-content @focus="focusKeepEditing">
      <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>{{ title }}</h2></AcornHeading></header>
      <div data-acorn-confirmation-dialog-body>
        <AcornBox><AcornText><p data-acorn-confirmation-dialog-message>{{ message }}</p></AcornText></AcornBox>
      </div>
      <footer>
        <AcornButton variant="secondary" size="sm"><button ref="keepEditing" type="button" data-acorn-confirmation-dialog-cancel>Keep editing</button></AcornButton>
        <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Discard changes</button></AcornButton>
      </footer>
    </section>
  </AcornConfirmationDialog>
</template>
