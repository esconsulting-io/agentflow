<script setup lang="ts">
import { computed, ref } from "vue";
import { AcornConfigurationForm } from "@es-agentflow/acorn-ui-vue";
import type { AcornConfigurationFormRef, ConfigurationChangeDetail, ConfigurationFormConfiguration, ConfigurationFormLayout } from "@es-agentflow/acorn-ui-vue";
import SettingsSection from "./SettingsSection.vue";
import { withRequiredLabels } from "../../lib/required-label";

const props = withDefaults(defineProps<{
  configuration: ConfigurationFormConfiguration;
  mode: "edit" | "display";
  layout?: ConfigurationFormLayout;
  fieldErrors?: Readonly<Record<string, string>>;
}>(), { fieldErrors: () => ({}), layout: "sectioned" });
const emit = defineEmits<{ "configuration-change": [detail: ConfigurationChangeDetail] }>();
const element = ref<HTMLElement | null>(null);
const forms = new Map<string, AcornConfigurationFormRef>();
function formRef(key: string, value: unknown) {
  if (value) forms.set(key, value as AcornConfigurationFormRef);
  else forms.delete(key);
}
const groups = computed(() => {
  const configuration = props.mode === "edit" ? withRequiredLabels(props.configuration) : props.configuration;
  const declared = configuration.groups ?? [];
  const keys = [...new Set(configuration.fields.map(field => field.group ?? "general"))];
  return keys.map(key => {
    const group = declared.find(item => item.key === key);
    const fields = configuration.fields.filter(field => (field.group ?? "general") === key).map(({ group: _group, ...field }) => field);
    const keys = new Set(fields.map(field => field.key));
    const pick = <T,>(record: Readonly<Record<string, T>>) => Object.fromEntries(Object.entries(record).filter(([key]) => keys.has(key)));
    return {
      key,
      title: group?.label ?? "Configuration",
      configuration: { fields, values: pick(configuration.values), defaults: pick(configuration.defaults) },
    };
  });
});
const groupErrors = computed(() => new Map(groups.value.map(group => [group.key,
  Object.fromEntries(group.configuration.fields.flatMap(({ key }) =>
    key in props.fieldErrors ? [[key, props.fieldErrors[key]]] : [])) as Readonly<Record<string, string>>,
])));
const values = () => Object.assign({}, ...[...forms.values()].map(form => form.element?.values ?? {}));
defineExpose({ element, values });
</script>

<template>
  <div ref="element" class="settings-configuration-groups">
    <SettingsSection v-for="group in groups" :key="group.key" variant="card" :title="group.title">
      <div data-acorn-settings-rows>
        <slot name="before-fields" :group-key="group.key" />
        <AcornConfigurationForm :ref="value => formRef(group.key, value)" :configuration="group.configuration" :mode="mode" :layout="layout" :field-errors="groupErrors.get(group.key)" @configuration-change="emit('configuration-change', $event)" />
        <slot name="after-fields" :group-key="group.key" />
      </div>
    </SettingsSection>
  </div>
</template>

<style scoped>
.settings-configuration-groups { display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--acorn-space-2xl); min-inline-size: 0; }
</style>
