<script setup lang="ts">
import { ref } from 'vue';
import { AcornBox, AcornButton, AcornHeading, AcornStack, AcornText } from '@esconsulting-io/acorn-ui-vue';
import type { ProjectBrief } from './definition';

defineProps<{ value: ProjectBrief }>();
const expanded = ref(false);
const labels = { planned: 'Planned', active: 'In progress', done: 'Done' };
</script>

<template>
  <AcornBox>
    <AcornStack>
      <AcornHeading size="md"><h2>{{ value.title }}</h2></AcornHeading>
      <AcornText><p>{{ value.summary }}</p></AcornText>
      <AcornButton variant="secondary" size="sm">
        <button type="button" :aria-expanded="expanded" @click="expanded = !expanded">
          {{ expanded ? 'Hide milestones' : 'Show milestones' }}
        </button>
      </AcornButton>
      <AcornText v-if="expanded">
        <ul aria-label="Project milestones">
          <li v-for="(milestone, index) in value.milestones" :key="index">{{ milestone.name }} · {{ labels[milestone.status] }}</li>
        </ul>
      </AcornText>
    </AcornStack>
  </AcornBox>
</template>
