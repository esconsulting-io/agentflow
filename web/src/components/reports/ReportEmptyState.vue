<script setup lang="ts">
import { AcornEmptyState } from "@esconsulting-io/acorn-ui-vue";
import type { EmptyStateValue, EmptyStateVariant } from "@esconsulting-io/acorn-ui-vue";
import type { AppIconName } from "../../lib/icons";
import AppIcon from "../AppIcon.vue";

withDefaults(defineProps<{
  value: EmptyStateValue;
  variant?: EmptyStateVariant;
  icon?: AppIconName;
}>(), { variant: "plain", icon: "concept.analytics" });
</script>

<template>
  <AcornEmptyState :value="value" :variant="variant">
    <template #graphic><AppIcon :name="icon" /></template>
  </AcornEmptyState>
</template>
