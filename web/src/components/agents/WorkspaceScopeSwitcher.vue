<script setup lang="ts">
import { legacyHierarchy, legacyCopy } from "../../lib/standalone-access";
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { AcornButton, AcornPopover, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import type { PopoverOpenChangeDetail } from "@esconsulting-io/acorn-ui-vue";
import AppIcon from "../AppIcon.vue";
import ScopePickerForm from "./ScopePickerForm.vue";
import { contextLabel } from "../../lib/workspace-scope";
import type { ScopeDirectory, WorkspaceContext } from "../../lib/workspace-scope";
const props = defineProps<{ directory: ScopeDirectory; active: WorkspaceContext; compact?: boolean; disabled?: boolean; canManageScopes?: boolean }>();
const emit = defineEmits<{ apply: [context: WorkspaceContext]; 'open-scopes': [] }>();
const switchLabel = computed(() => legacyHierarchy(props.active.provider) ? legacyCopy.switch : "Switch scope");
const open = ref(false), label = computed(() => contextLabel(props.active));
let prefetchController: AbortController | null = null;
function prefetch() {
  if (props.disabled || open.value) return;
  prefetchController?.abort();
  const controller = prefetchController = new AbortController();
  void props.directory.providers(controller.signal).catch(() => {});
}
watch(() => props.directory, () => { prefetchController?.abort(); prefetchController = null; });
watch(() => props.active, () => { open.value = false; });
onBeforeUnmount(() => prefetchController?.abort());
function toggle(event: CustomEvent<PopoverOpenChangeDetail>) { if (event.target === event.currentTarget) open.value = event.detail.open; }
function apply(context: WorkspaceContext) { open.value = false;emit("apply", context); }
</script>
<template>
  <AcornPopover :open="open" controlled placement="bottom-start" @popover-open-change="toggle">
    <div @pointerenter="prefetch">
    <button v-if="compact" type="button" data-acorn-popover-trigger data-acorn-navigation-utility :disabled="disabled" :aria-label="`${switchLabel}. Current: ${label}`"><span data-acorn-navigation-icon><AppIcon name="navigation.scope" /></span></button>
    <AcornButton v-else variant="ghost" size="sm"><button type="button" data-acorn-popover-trigger :disabled="disabled" :aria-label="`${switchLabel}. Current: ${label}`"><span class="workspace-scope-label">{{ label }}</span><AppIcon name="navigation.expand" data-acorn-button-icon="end" /></button></AcornButton>
    </div>
    <div data-acorn-popover-content :aria-label="switchLabel" hidden class="workspace-scope-picker">
      <AcornStack v-if="open">
        <ScopePickerForm :directory="directory" :active="active" @apply="apply" @cancel="open = false" />
        <div v-if="canManageScopes">
          <AcornButton variant="ghost" size="sm"><button type="button" :disabled="disabled" @click="emit('open-scopes')">Manage scopes</button></AcornButton>
        </div>
      </AcornStack>
    </div>
  </AcornPopover>
</template>
