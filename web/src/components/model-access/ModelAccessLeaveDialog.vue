<script setup lang="ts">
import { ref } from 'vue';
import { AcornBox, AcornButton, AcornDialog, AcornSurfaceHeader } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';

defineProps<{
  open: boolean;
  title: string;
  description: string;
  returnFocus: HTMLElement | null;
}>();
const emit = defineEmits<{ keep: []; discard: [] }>();
const keepButton = ref<HTMLButtonElement | null>(null);
</script>

<template>
  <AcornDialog :open="open" controlled :initial-focus-element="keepButton" :final-focus-element="returnFocus"
    @dialog-open-change="!$event.detail.open && emit('keep')">
    <section data-acorn-dialog-content class="agents-dialog">
      <header>
        <AcornSurfaceHeader>
          <AcornHeading slot="heading" size="sm"><h2 data-acorn-dialog-title>{{ title }}</h2></AcornHeading>
        </AcornSurfaceHeader>
      </header>
      <div data-acorn-dialog-body>
        <AcornBox><AcornText size="sm"><p>{{ description }}</p></AcornText></AcornBox>
      </div>
      <footer class="agents-dialog-actions">
        <AcornButton variant="secondary" size="sm">
          <button ref="keepButton" type="button" data-acorn-dialog-close @click="emit('keep')">Keep editing</button>
        </AcornButton>
        <AcornButton variant="primary" size="sm">
          <button type="button" @click="emit('discard')">Discard changes</button>
        </AcornButton>
      </footer>
    </section>
  </AcornDialog>
</template>
