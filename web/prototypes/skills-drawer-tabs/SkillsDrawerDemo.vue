<script setup lang="ts">
import { ref, shallowRef } from 'vue';
import {
  AcornAppLayout, AcornButton, AcornHeading, AcornMainContent, AcornMainWorkArea, AcornStack, AcornSurfaceHeader, AcornText,
} from '@esconsulting-io/acorn-ui-vue';
import AppIcon from '../../src/components/AppIcon.vue';
import SkillDrawerPreview from './SkillDrawerPreview.vue';
import { sampleSkillDraft, skill } from './sample-skill';

const open = ref(true);
const launcher = ref<HTMLButtonElement | null>(null);
const saved = shallowRef(sampleSkillDraft);
</script>

<template>
  <AcornAppLayout>
    <AcornMainWorkArea variant="shell-navigation" main-content-scroll="auto">
      <template #surface-header>
        <AcornSurfaceHeader>
          <AcornText slot="heading" size="sm"><span>Skills drawer prototype</span></AcornText>
        </AcornSurfaceHeader>
      </template>
      <template #main-content>
        <AcornMainContent>
          <AcornStack align="start">
            <AcornHeading size="xl"><h1>Skills</h1></AcornHeading>
            <AcornButton variant="secondary">
              <button ref="launcher" type="button" @click="open = true">
                <AppIcon name="page.skills" data-acorn-button-icon="start" />{{ skill.name }}
              </button>
            </AcornButton>
          </AcornStack>
        </AcornMainContent>
      </template>
    </AcornMainWorkArea>
  </AcornAppLayout>
  <SkillDrawerPreview v-if="open" v-model:saved="saved" :return-focus="launcher" @close="open = false" />
</template>
