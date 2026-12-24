<script setup lang="ts">
import { AcornBox, AcornButton, AcornConfirmationDialog } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
defineProps<{ open: boolean; title: string; message: string; confirm: string; cancel: string; source: HTMLElement | null }>();
const emit = defineEmits<{ accept: []; dismiss: [] }>();
</script>
<template>
  <AcornConfirmationDialog :open="open" :final-focus-element="source" hide-header-close
    @confirmation-action="$event.detail.action === 'confirm' ? emit('accept') : emit('dismiss')">
    <section data-acorn-confirmation-dialog-content>
      <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>{{ title }}</h2></AcornHeading></header>
      <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>{{ message }}</p></AcornText></AcornBox></div>
      <footer>
        <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>{{ cancel }}</button></AcornButton>
        <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>{{ confirm }}</button></AcornButton>
      </footer>
    </section>
  </AcornConfirmationDialog>
</template>
