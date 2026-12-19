<script setup lang="ts">
import { AcornButton, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import type { TopicsRepository } from "../../lib/conversation-topics";
import { modelAccessPath } from "../../lib/model-access";
import { AcornHeading } from "../AcornTypography";
import TaggingModelForm from "./TaggingModelForm.vue";

defineProps<{ repository?: TopicsRepository; link: (path: string) => string }>();
const emit = defineEmits<{ navigate: [event: MouseEvent, path: string] }>();
</script>

<template>
  <AcornStack>
    <div><AcornButton variant="ghost" size="sm"><a :href="link(modelAccessPath)" @click="emit('navigate', $event, modelAccessPath)">Back to Model Access</a></AcornButton></div>
    <AcornHeading size="xl"><h1 id="agents-page-heading" tabindex="-1">Conversation topics model</h1></AcornHeading>
    <TaggingModelForm :repository="repository" />
  </AcornStack>
</template>
