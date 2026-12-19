<script setup lang="ts">
import { computed } from "vue";
import { AcornConfigurationForm } from "@esconsulting-io/acorn-ui-vue";
import type { ConfigurationFormConfiguration } from "@esconsulting-io/acorn-ui-vue";

const props = defineProps<{ modelLabel: string; label?: string }>();
const values = { model: "current" };
const display = computed<ConfigurationFormConfiguration>(() => ({
  fields: [{ key: "model", kind: "select", label: props.label ?? "Model", options: [{ value: values.model, label: props.modelLabel }] }],
  values,
  defaults: values,
}));
</script>

<template>
  <AcornConfigurationForm :configuration="display" mode="display" layout="sectioned" />
</template>
