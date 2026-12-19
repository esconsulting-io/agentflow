<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { acceptSynchronousRequest, AcornContentSection, AcornStack, AcornTabs } from "@esconsulting-io/acorn-ui-vue";
import type { AcornTabsRef, TabsChangeRequestDetail } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading } from "../AcornTypography";

export interface SettingsPageTab {
  readonly id: string;
  readonly label: string;
}

const props = withDefaults(defineProps<{
  title?: string;
  headingLevel?: 1 | 2;
  tabs?: readonly SettingsPageTab[];
  activeTab?: string | null;
  tabsLabel?: string;
}>(), {
  headingLevel: 2,
  tabs: () => [],
  tabsLabel: "Settings sections",
});

const emit = defineEmits<{ "update:activeTab": [value: string | null] }>();
const tabsRef = ref<AcornTabsRef | null>(null);
let tabRequest = 0;
const localActiveTab = ref<string | null>(props.tabs[0]?.id ?? null);
const activeTab = computed(() => {
  const requested = props.activeTab === undefined ? localActiveTab.value : props.activeTab;
  return props.tabs.some(tab => tab.id === requested) ? requested : props.tabs[0]?.id ?? null;
});
const headingTag = computed(() => props.headingLevel === 1 ? "h1" : "h2");

watch(() => props.activeTab, value => {
  if (value !== undefined) localActiveTab.value = value;
});
watch(() => props.tabs.map(tab => tab.id).join("\u0000"), () => {
  if (!props.tabs.some(tab => tab.id === localActiveTab.value)) localActiveTab.value = props.tabs[0]?.id ?? null;
});

function requestTabChange(event: CustomEvent<TabsChangeRequestDetail>) {
  const element = tabsRef.value?.element;
  if (event.target !== element) return;
  const previousFocus = document.activeElement;
  const value = event.detail.value;
  if (!props.tabs.some(tab => tab.id === value) || !acceptSynchronousRequest({
    name: "tabs-change-request", event, element, state: localActiveTab,
  })) {
    event.preventDefault();
    return;
  }
  const request = ++tabRequest;
  emit("update:activeTab", value);
  requestAnimationFrame(() => {
    if (request !== tabRequest || !element?.isConnected || element !== tabsRef.value?.element || value === activeTab.value) return;
    const focused = document.activeElement;
    const restoreFocus = focused === previousFocus || focused === document.body || element.contains(focused);
    element.value = activeTab.value;
    localActiveTab.value = activeTab.value;
    if (restoreFocus) element.querySelector<HTMLElement>(':scope > [data-acorn-tabs-list] > [aria-selected="true"]')?.focus({ preventScroll: true });
  });
}
</script>

<template>
  <AcornStack class="settings-page">
    <AcornStack v-if="title || $slots.controls">
      <AcornContentSection v-if="title">
        <AcornHeading slot="heading" size="xl">
          <component :is="headingTag">{{ title }}</component>
        </AcornHeading>
      </AcornContentSection>
      <slot name="controls" />
    </AcornStack>

    <slot name="feedback" />

    <AcornTabs
      v-if="tabs.length"
      ref="tabsRef"
      class="surface-tabs settings-page-tabs"
      :value="activeTab"
      :controlled="true"
      :label="tabsLabel"
      @tabs-change-request="requestTabChange"
    >
      <div data-acorn-tabs-list>
        <button v-for="tab in tabs" :key="tab.id" type="button" :data-acorn-tabs-tab="tab.id">{{ tab.label }}</button>
      </div>
      <div v-if="$slots['tab-controls']" data-acorn-tabs-controls>
        <slot name="tab-controls" :active-tab="activeTab" />
      </div>
      <div data-acorn-tabs-panels>
        <section v-for="tab in tabs" :key="tab.id" :data-acorn-tabs-panel="tab.id">
          <AcornStack class="settings-page-panel">
            <slot :name="tab.id" />
          </AcornStack>
        </section>
      </div>
    </AcornTabs>

    <AcornStack v-else class="settings-page-content">
      <slot />
    </AcornStack>
  </AcornStack>
</template>

<style scoped>
.settings-page, .settings-page-panel, .settings-page-content { min-inline-size: 0; }
.settings-page-tabs > [data-acorn-tabs-panels] { margin-block-start: var(--acorn-space-2xl); }
</style>
