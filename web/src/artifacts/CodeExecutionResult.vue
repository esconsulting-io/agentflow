<script lang="ts">
import { z } from 'zod';

export const codeExecutionResult = z.object({
  language: z.enum(['python', 'javascript']),
  status: z.enum(['success', 'error']),
  code: z.string(),
  stdout: z.string(),
  stdout_truncated: z.boolean(),
  result: z.json(),
  error: z.string().nullable(),
  execution_time: z.number().nonnegative(),
  dataset: z.object({ rows: z.number().int().nonnegative(), truncated: z.boolean() }).nullable(),
});
</script>

<script setup lang="ts">
import { computed } from 'vue';
import { AcornBadge, AcornCodeViewer, AcornStack, AcornTabs, AcornText } from '@es-agentflow/acorn-ui-vue';

const props = defineProps<{ run: z.infer<typeof codeExecutionResult>; headerStatus?: HTMLElement }>();
const language = computed(() => props.run.language === 'python' ? 'Python' : 'JavaScript');
const duration = computed(() => props.run.execution_time < 1
  ? Math.round(props.run.execution_time * 1000) + ' ms'
  : props.run.execution_time.toFixed(2) + ' s');
</script>

<template>
  <Teleport v-if="headerStatus" :to="headerStatus">
    <AcornBadge size="sm" :tone="run.status === 'success' ? 'success' : 'danger'">
      {{ run.status === 'success' ? 'Completed' : 'Failed' }}
    </AcornBadge>
  </Teleport>
  <AcornTabs class="surface-tabs" value="output" label="Execution details">
    <div data-acorn-tabs-list="underline">
      <button type="button" data-acorn-tabs-tab="output">Output</button>
      <button type="button" data-acorn-tabs-tab="code">{{ language }}</button>
    </div>
    <div class="execution-panels" data-acorn-tabs-panels>
      <section data-acorn-tabs-panel="output">
        <AcornStack>
          <AcornText tone="secondary"><p>{{ duration }}<template v-if="run.dataset"> · {{ run.dataset.rows.toLocaleString() }} {{ run.dataset.rows === 1 ? 'row' : 'rows' }}{{ run.dataset.truncated ? ' (partial dataset)' : '' }}</template></p></AcornText>
          <AcornCodeViewer v-if="run.error" :content="run.error" language="plaintext" label="Error" show-copy wrap :line-numbers="false" />
          <AcornCodeViewer v-if="run.stdout" :content="run.stdout" language="plaintext" label="Console" show-copy wrap :line-numbers="false" />
          <AcornText v-if="run.stdout_truncated" tone="secondary"><p>Console output was truncated.</p></AcornText>
          <AcornCodeViewer v-if="run.status === 'success' && (run.result !== null || !run.stdout)" :content="JSON.stringify(run.result, null, 2)" language="json" label="Result" show-copy wrap :line-numbers="false" />
        </AcornStack>
      </section>
      <section data-acorn-tabs-panel="code">
        <AcornCodeViewer :content="run.code" :language="run.language" :label="language + ' source'" show-copy wrap />
      </section>
    </div>
  </AcornTabs>
</template>

<style scoped>
.execution-panels { padding-block-start: var(--acorn-space-md); }
</style>
