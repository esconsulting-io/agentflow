<script setup lang="ts">
import { nextTick, ref, watch } from 'vue';
import { AcornBox, AcornButton, AcornContentSection, AcornTooltip } from '@esconsulting-io/acorn-ui-vue';
import { AcornText } from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import { toolsActiveElement } from '../../lib/tools-focus';

const props = defineProps<{
  visible: boolean;
  form?: string;
  busy: boolean;
  disabled: boolean;
  clearDisabled: boolean;
  returnFocus: HTMLElement | (() => void) | null;
  placement?: 'page' | 'drawer';
  statusText?: string;
  saveLabel?: string;
  clearLabel?: string;
  saveReason?: string;
  clearReason?: string;
  hideSave?: boolean;
  message?: string;
}>();
const emit = defineEmits<{ clear: []; save: [] }>();
const root = ref<InstanceType<typeof AcornBox> | null>(null);

function save(event: MouseEvent) {
  if (props.disabled) event.preventDefault();
  else if (!props.form) emit('save');
}

watch(() => props.visible, async visible => {
  if (visible || !root.value?.element?.contains(toolsActiveElement())) return;
  await nextTick();
  if (props.visible || toolsActiveElement() !== document.body) return;
  if (typeof props.returnFocus === 'function') props.returnFocus();
  else props.returnFocus?.focus({ preventScroll: true });
}, { flush: 'pre' });
</script>

<template>
  <component
    :is="placement ? AcornContentSection : 'div'"
    v-if="visible"
    :class="{ 'unsaved-changes-framed': placement, 'unsaved-changes-page-footer': placement === 'page' }"
    :body-surface="placement ? 'framed' : undefined"
  >
    <AcornBox ref="root" class="unsaved-changes-footer" :class="{ 'unsaved-changes-floating': placement === 'drawer' }" :inset="placement ? 'md' : 'none'">
      <div role="status" class="unsaved-changes-message">
        <AppIcon name="status.warning" />
        <AcornText size="sm"><p>{{ statusText ?? message ?? 'There are unsaved changes' }}</p></AcornText>
      </div>
      <div class="unsaved-changes-actions">
        <AcornTooltip class="unsaved-changes-action">
          <AcornButton variant="secondary" size="sm">
            <button type="button" :aria-disabled="clearDisabled ? 'true' : undefined" @click="!clearDisabled && emit('clear')">{{ clearLabel ?? 'Clear' }}</button>
          </AcornButton>
          <template #content><span>{{ clearDisabled ? clearReason || (busy ? 'Wait for saving to finish.' : 'Check the saved state before clearing changes.') : '' }}</span></template>
        </AcornTooltip>
        <AcornTooltip v-if="!hideSave" class="unsaved-changes-action">
          <AcornButton variant="primary" size="sm" :loading="busy">
            <button :type="form ? 'submit' : 'button'" :form="form" :aria-disabled="disabled ? 'true' : undefined" @click="save">{{ saveLabel ?? 'Save' }}</button>
          </AcornButton>
          <template #content><span>{{ disabled ? saveReason || (busy ? 'Wait for saving to finish.' : 'Check the settings and saved state before saving.') : '' }}</span></template>
        </AcornTooltip>
      </div>
    </AcornBox>
  </component>
</template>

<style scoped>
.unsaved-changes-footer {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  inline-size: 100%;
  min-inline-size: 0;
}

.unsaved-changes-framed {
  --acorn-card-shadow: var(--acorn-shadow-lg);
}

.unsaved-changes-floating {
  justify-content: center;
}

.unsaved-changes-page-footer {
  margin-block: var(--acorn-space-xs) var(--acorn-space-lg);
  margin-inline: var(--acorn-space-md);
}

.unsaved-changes-message {
  margin-inline-end: var(--acorn-space-sm);
  display: flex;
  align-items: center;
  gap: var(--acorn-space-sm);
}

.unsaved-changes-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: end;
  gap: var(--acorn-space-sm);
  margin-inline-start: auto;
}

.unsaved-changes-floating .unsaved-changes-actions {
  justify-content: center;
  margin-inline-start: 0;
}

.unsaved-changes-action {
  display: flex;
}
</style>
