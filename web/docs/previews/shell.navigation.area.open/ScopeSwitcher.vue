<script setup lang="ts">
import { computed, ref } from "vue";
import { AcornButton, AcornPopover, AcornSelect, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import type { PopoverOpenChangeDetail, SelectChangeRequestDetail, SelectElement } from "@esconsulting-io/acorn-ui-vue";
import AppIcon from "../../../src/components/AppIcon.vue";
import { contextLabels, previewLevels, previewProducts, scopeOptions, validContext, type PreviewScopeSelection } from "./scope-fixtures";

const props = defineProps<{ modelValue: PreviewScopeSelection; compact?: boolean }>();
const emit = defineEmits<{ "update:modelValue": [selection: PreviewScopeSelection] }>();
const open = ref(false);
const draft = ref<PreviewScopeSelection>({ ...props.modelValue, scopeIds: [...props.modelValue.scopeIds] });
const announcement = ref("");
const current = computed(() => contextLabels(props.modelValue));
const draftLabels = computed(() => contextLabels(draft.value));
const changed = computed(() => draft.value.productId !== props.modelValue.productId ||
  draft.value.scopeIds.join("/") !== props.modelValue.scopeIds.join("/"));
const fields = computed(() => previewLevels.slice(1).map((level, index) => ({
  level, index, options: scopeOptions(draft.value, index),
})).filter((field) => field.options.length));
const parentValue = "parent-level";

function onOpenChange(event: CustomEvent<PopoverOpenChangeDetail>) {
  if (event.detail.open) draft.value = { ...props.modelValue, scopeIds: [...props.modelValue.scopeIds] };
  open.value = event.detail.open;
}

function changeProduct(event: CustomEvent<SelectChangeRequestDetail>) {
  const value = event.detail.value;
  if (!previewProducts.some((product) => product.id === value)) return;
  draft.value = { productId: value!, scopeIds: [] };
  (event.currentTarget as SelectElement).value = value;
}

function changeScope(index: number, event: CustomEvent<SelectChangeRequestDetail>) {
  const value = event.detail.value;
  if (value !== parentValue && !scopeOptions(draft.value, index).some((scope) => scope.id === value)) return;
  draft.value = { productId: draft.value.productId, scopeIds: [
    ...draft.value.scopeIds.slice(0, index), ...(value === parentValue ? [] : [value!]),
  ] };
  (event.currentTarget as SelectElement).value = value;
}

function apply() {
  if (!changed.value || !validContext(draft.value)) return;
  const selection = { productId: draft.value.productId, scopeIds: [...draft.value.scopeIds] };
  const labels = contextLabels(selection);
  emit("update:modelValue", selection);
  announcement.value = `Context changed to ${labels.product}, ${labels.path}.`;
  open.value = false;
}
</script>

<template>
  <AcornPopover class="scope-switcher" :open="open" controlled placement="bottom-start" @popover-open-change="onOpenChange">
    <button v-if="compact" type="button" data-acorn-popover-trigger data-acorn-navigation-utility :aria-label="`Switch product and scope. Current: ${current.product}, ${current.path}`"><span data-acorn-navigation-icon><AppIcon name="navigation.scope" /></span></button>
    <AcornButton v-else variant="ghost" size="sm" class="scope-trigger">
      <button type="button" data-acorn-popover-trigger :aria-label="`Switch product and scope. Current: ${current.product}, ${current.path}`">
        <span class="current-context-label"><span>{{ current.product }}</span><span class="context-divider" aria-hidden="true">/</span><span>{{ current.path }}</span></span>
        <AppIcon name="navigation.expand" class="context-chevron" data-acorn-button-icon="end" />
      </button>
    </AcornButton>
    <div data-acorn-popover-content aria-labelledby="scope-picker-title" hidden class="scope-picker">
        <AcornStack class="scope-picker-stack">
          <div class="scope-picker-heading"><h2 id="scope-picker-title">Switch product and scope</h2><p>Applies across all product areas.</p></div>
          <form @submit.prevent="apply">
            <AcornStack class="scope-form-stack">
              <div class="scope-field">
                <label for="scope-product">Product</label>
                <AcornSelect :value="draft.productId" controlled size="md" @select-change-request="changeProduct">
                  <select id="scope-product" data-acorn-select-control name="product">
                    <option v-for="product in previewProducts" :key="product.id" :value="product.id">{{ product.display_name }}</option>
                  </select>
                </AcornSelect>
              </div>
              <div v-for="field in fields" :key="`${draft.productId}-${field.level.id}`" class="scope-field">
                <label :for="`scope-${field.level.id}`">{{ field.level.label }}</label>
                <AcornSelect :value="draft.scopeIds[field.index] ?? parentValue" controlled size="md" @select-change-request="changeScope(field.index, $event)">
                  <select :id="`scope-${field.level.id}`" data-acorn-select-control :name="field.level.id">
                    <option :value="parentValue">{{ field.index === 0 ? 'Product level' : `${previewLevels[field.index]!.label} level` }}</option>
                    <option v-for="scope in field.options" :key="scope.id" :value="scope.id">{{ scope.display_name }}</option>
                  </select>
                </AcornSelect>
              </div>
              <div class="scope-selection-summary"><span>Selected context</span><strong>{{ draftLabels.product }} / {{ draftLabels.path }}</strong></div>
              <div class="scope-actions">
                <AcornButton variant="secondary" size="sm"><button type="button" @click="open = false">Cancel</button></AcornButton>
                <AcornButton variant="primary" size="sm"><button type="submit" :disabled="!changed || !validContext(draft)">Apply context</button></AcornButton>
              </div>
            </AcornStack>
          </form>
        </AcornStack>
    </div>
  </AcornPopover>
  <span class="sr-only" role="status" aria-live="polite">{{ announcement }}</span>
</template>
