<script setup lang="ts">
import { computed } from 'vue';
import { AcornBadge, AcornStack, AcornTabs, AcornText } from '@es-agentflow/acorn-ui-vue';
import FileContentPreview from '../components/FileContentPreview.vue';
import SkillFilesPane from '../components/skills/SkillFilesPane.vue';
import type { SkillDraft } from '../lib/responses/skills';
import { instructionsBody, instructionsLift } from '../lib/skills-preview';

const props = defineProps<{ draft: SkillDraft; headerStatus?: HTMLElement; title: string; state?: Record<string, unknown> }>();
const primary = 'SKILL.md';
const paths = computed(() => [primary, ...Object.keys(props.draft.files).filter(path => path !== primary)]);
const rendered = computed(() => instructionsBody(props.draft.body, props.draft.name));
const headingLevel = computed(() => 3 - instructionsLift(props.draft.body, props.draft.name));
const status = computed(() => props.state?.discarded ? 'Discarded' : props.state?.created || props.state?.skill_id ? 'Created' : 'Draft');
</script>

<template>
  <Teleport v-if="headerStatus" :to="headerStatus">
    <AcornBadge size="sm" :tone="status === 'Created' ? 'success' : 'neutral'">{{ status }}</AcornBadge>
  </Teleport>
  <AcornTabs class="surface-tabs" value="overview" label="Skill sections">
    <div data-acorn-tabs-list="underline">
      <button type="button" data-acorn-tabs-tab="overview">Overview</button>
      <button type="button" data-acorn-tabs-tab="files">Files · {{ paths.length }}</button>
    </div>
    <div data-acorn-tabs-panels>
      <section data-acorn-tabs-panel="overview">
        <AcornStack class="skill-summary">
          <AcornText v-if="title !== draft.name" weight="strong"><span>{{ draft.name }}</span></AcornText>
          <AcornText tone="secondary"><p>{{ draft.description }}</p></AcornText>
          <AcornStack v-if="draft.tags.length" direction="inline" class="skill-tags">
            <AcornBadge v-for="tag in draft.tags" :key="tag" size="sm">{{ tag }}</AcornBadge>
          </AcornStack>
          <AcornText v-if="draft.required_tools.length" size="sm"><p>Required tools · {{ draft.required_tools.join(', ') }}</p></AcornText>
          <FileContentPreview :title="primary" :content="draft.body" :rendered-markdown="rendered"
            language="markdown" :heading-level="headingLevel" markdown-typography="ui" />
        </AcornStack>
      </section>
      <section data-acorn-tabs-panel="files">
        <div class="skill-files">
          <SkillFilesPane :draft="draft" :paths="paths" :primary-path="primary"
            :playbook-rendered="rendered" :playbook-heading-level="headingLevel" />
        </div>
      </section>
    </div>
  </AcornTabs>
</template>

<style scoped>
.skill-summary { margin-block-start: var(--acorn-space-md); }
.skill-tags { --acorn-stack-gap: var(--acorn-space-xs); }
.skill-files { block-size: 65dvh; margin-block-start: var(--acorn-space-md); }
</style>
