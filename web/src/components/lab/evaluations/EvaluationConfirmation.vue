<script setup lang="ts">
import { ref } from "vue";
import { AcornBox, AcornButton, AcornDialog, AcornSurfaceHeader } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
defineProps<{ open: boolean; title: string; message: string; confirm: string; cancel: string; source: HTMLElement | null }>();
defineEmits<{ accept: []; dismiss: [] }>();
const dismiss = ref<HTMLButtonElement | null>(null);
</script>
<template>
  <AcornDialog :open="open" controlled :initial-focus-element="dismiss" :final-focus-element="source" @dialog-open-change="!$event.detail.open && $emit('dismiss')">
    <section data-acorn-dialog-content>
      <header><AcornSurfaceHeader><AcornHeading slot="heading" size="sm"><h2 data-acorn-dialog-title>{{ title }}</h2></AcornHeading></AcornSurfaceHeader></header>
      <div data-acorn-dialog-body><AcornBox><AcornText size="sm"><p>{{ message }}</p></AcornText></AcornBox></div>
      <footer data-acorn-dialog-footer>
        <AcornButton variant="secondary" size="sm"><button ref="dismiss" type="button" data-acorn-dialog-close @click="$emit('dismiss')">{{ cancel }}</button></AcornButton>
        <AcornButton variant="destructive" size="sm"><button type="button" @click="$emit('accept')">{{ confirm }}</button></AcornButton>
      </footer>
    </section>
  </AcornDialog>
</template>
