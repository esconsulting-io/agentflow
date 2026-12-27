<script lang="ts">
import { z } from 'zod';

export const toolDraft = z.object({
  name: z.string(),
  description: z.string(),
  function_code: z.string(),
  args_schema: z.record(z.string(), z.unknown()),
  group: z.string().nullish(),
  tags: z.array(z.string()).optional(),
  approval_required: z.boolean().optional(),
});
</script>

<script setup lang="ts">
import { computed } from 'vue';
import { AcornBadge, AcornCodeViewer, AcornInformationList, AcornStack, AcornTabs, AcornText } from '@es-agentflow/acorn-ui-vue';
import ToolParameterBreakdown from '../components/tools/ToolParameterBreakdown.vue';

const props = defineProps<{ draft: z.infer<typeof toolDraft>; headerStatus?: HTMLElement; state?: Record<string, unknown> }>();
const status = computed(() => props.state?.discarded ? 'Discarded' : props.state?.created || props.state?.tool_id ? 'Created' : 'Draft');
</script>

<template>
  <Teleport v-if="headerStatus" :to="headerStatus">
    <AcornBadge size="sm" :tone="status === 'Created' ? 'success' : 'neutral'">{{ status }}</AcornBadge>
  </Teleport>
  <AcornTabs class="surface-tabs" value="overview" label="Tool sections">
    <div data-acorn-tabs-list="underline">
      <button type="button" data-acorn-tabs-tab="overview">Overview</button>
      <button type="button" data-acorn-tabs-tab="code">Code</button>
    </div>
    <div class="tool-panels" data-acorn-tabs-panels>
      <section data-acorn-tabs-panel="overview">
        <AcornStack>
          <AcornText tone="secondary"><p>{{ draft.description }}</p></AcornText>
          <AcornInformationList v-if="draft.group || draft.tags?.length || draft.approval_required !== undefined" separators="none">
            <dl>
              <div v-if="draft.group"><dt>Group</dt><dd>{{ draft.group }}</dd></div>
              <div v-if="draft.tags?.length"><dt>Tags</dt><dd>{{ draft.tags.join(', ') }}</dd></div>
              <div v-if="draft.approval_required !== undefined"><dt>Approval</dt><dd>{{ draft.approval_required ? 'Required' : 'Not required' }}</dd></div>
            </dl>
          </AcornInformationList>
          <ToolParameterBreakdown :schema="draft.args_schema" />
        </AcornStack>
      </section>
      <section data-acorn-tabs-panel="code">
        <AcornCodeViewer :content="draft.function_code" language="javascript" label="Tool source" wrap />
      </section>
    </div>
  </AcornTabs>
</template>

<style scoped>
.tool-panels { padding-block-start: var(--acorn-space-md); }
</style>
