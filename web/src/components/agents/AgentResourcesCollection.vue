<script setup lang="ts">
// Assigned skills or artifact types of a saved agent. Owner: P12. The props and events are the ones
// AgentsWorkspace.vue wires. `manage` is kept in the contract and never emitted:
// assignment is immediate (edit/P12Assignments.vue), and details open through P13's opener.
import type { AgentResource, ResourceSection } from "../../lib/agents";
import P12Assignments from "./edit/P12Assignments.vue";

defineProps<{
  section: Extract<ResourceSection, "skills" | "artifacts">;
  label: string;
  agentName: string;
  items: AgentResource[];
  loading: boolean;
  error: boolean;
  canEdit: boolean;
  editing: boolean;
}>();
const emit = defineEmits<{ retry: []; manage: [] }>();
</script>

<template>
  <P12Assignments :section="section" :label="label" :agent-name="agentName" :items="items" :loading="loading" :error="error" :editable="canEdit && editing" @retry="emit('retry')" />
</template>
