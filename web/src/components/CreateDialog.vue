<script setup lang="ts">
import { AcornBox, AcornButton, AcornDialog } from '@esconsulting-io/acorn-ui-vue';
import type { DialogOpenChangeDetail } from '@esconsulting-io/acorn-ui-vue';
import { ref } from 'vue';
import { AcornHeading } from './AcornTypography';
import AppIcon from './AppIcon.vue';

const props = defineProps<{
  open: boolean;
  title: string;
  formId?: string;
  submitLabel?: string;
  submitDisabled?: boolean;
  busy?: boolean;
  closeAriaLabel?: string;
  initialFocus: HTMLElement | null;
  returnFocus: HTMLElement | null;
}>();

const emit = defineEmits<{ close: [] }>();
const dialog = ref<InstanceType<typeof AcornDialog> | null>(null);
const heading = ref<HTMLElement | null>(null);

function requestClose(event: CustomEvent<DialogOpenChangeDetail>) {
  if (event.target === dialog.value?.element && !event.detail.open && !props.busy) emit('close');
}
</script>

<template>
  <AcornDialog ref="dialog" :open="open" controlled hide-header-close :initial-focus-element="initialFocus ?? heading"
    :final-focus-element="returnFocus" @dialog-open-change="requestClose">
    <section data-acorn-dialog-content>
      <header>
        <AcornHeading size="sm"><h2 ref="heading" tabindex="-1" data-acorn-dialog-title>{{ title }}</h2></AcornHeading>
        <AcornButton data-acorn-modal-header-close variant="ghost" size="icon-sm">
          <button type="button" data-acorn-dialog-close :disabled="busy" :aria-label="closeAriaLabel ?? 'Close dialog'">
            <AppIcon name="action.close" data-acorn-button-icon="start" />
          </button>
        </AcornButton>
      </header>
      <div data-acorn-dialog-body>
        <AcornBox><slot /></AcornBox>
      </div>
      <footer v-if="(formId && submitLabel) || $slots['footer-actions']">
        <!-- eslint-disable-next-line acorn/footer-buttons-only -- Consumers supply task buttons through this slot. -->
        <slot name="footer-actions" />
        <AcornButton v-if="formId && submitLabel" variant="primary" size="sm" :loading="busy">
          <button type="submit" :form="formId" :disabled="busy || submitDisabled">{{ submitLabel }}</button>
        </AcornButton>
      </footer>
    </section>
  </AcornDialog>
</template>
