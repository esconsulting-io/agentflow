<script setup lang="ts">
// Assigned tools, knowledge bases or guardrails of a saved agent. Owner: P12. The props and events
// are the ones AgentsWorkspace.vue wires; the section comes from the route, and `manage` is never
// emitted because assignment is immediate (edit/P12Assignments.vue).
import { computed } from "vue";
import type { AgentResource, ResourceSection } from "../../lib/agents";
import P12Assignments from "./edit/P12Assignments.vue";
import { useAgentScene } from "./scene-context";

defineProps<{ label: string; name: string; items: AgentResource[]; loading: boolean; error: boolean; editing: boolean }>();
const emit = defineEmits<{ retry: []; manage: [] }>();
const scene = useAgentScene();
const section = computed(() => scene.workspace.route.value.section as ResourceSection);
</script>

<template>
  <P12Assignments :section="section" :label="label" :agent-name="name" :items="items" :loading="loading" :error="error" :editable="editing" @retry="emit('retry')" />
</template>
