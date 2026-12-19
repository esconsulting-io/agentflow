<script setup lang="ts">
import { AcornInformationList, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import SkillTagsField from './SkillTagsField.vue';

defineProps<{ fields: readonly { label: string; value: string | null }[]; tags: readonly string[] }>();
</script>

<template>
  <AcornStack gap="--acorn-space-md">
    <AcornHeading size="sm"><h3>Skill details</h3></AcornHeading>
    <AcornInformationList layout="stacked" separators="none" value-width="full">
      <dl>
        <div v-for="field in fields" :key="field.label">
          <dt><AcornText size="sm" tone="secondary"><span>{{ field.label }}</span></AcornText></dt>
          <dd>
            <AcornText v-if="field.value !== null" size="md"><span>{{ field.value }}</span></AcornText>
            <SkillTagsField v-else input="" :tags="tags" :editing="false" :disabled="true" />
          </dd>
        </div>
      </dl>
    </AcornInformationList>
  </AcornStack>
</template>
