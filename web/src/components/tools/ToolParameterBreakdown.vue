<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../tables/responsive-columns';
import { computed, ref, useId } from 'vue';
import { AcornBadge, AcornButton, AcornButtonGroup, AcornCodeViewer, AcornContentSection, AcornHeading, AcornInlineAlert, AcornLoadingIndicator, AcornTable, AcornText } from '@esconsulting-io/acorn-ui-vue';
import AppIcon from '../AppIcon.vue';
import { toolParameters } from '../../lib/tool-execution';
import type { ToolParameter } from '../../lib/tool-execution';

const props = defineProps<{ schema?: Record<string, unknown>; loading?: boolean; error?: string }>();
const emit = defineEmits<{ retry: [] }>();
const headingId = useId();
const referenceId = useId();
const view = ref<'table' | 'schema'>('table');
const schemaJson = computed(() => props.schema ? JSON.stringify(props.schema, null, 2) : '');

interface ParameterRow extends ToolParameter {
  path: string[];
}

function schemaObject(value: unknown): Record<string, unknown> | undefined {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : undefined;
}

function parameterRows(schema: Record<string, unknown> | undefined, path: string[] = []): ParameterRow[] {
  const properties = schemaObject(schema?.properties);
  return toolParameters(schema).flatMap(parameter => {
    const fieldPath = [...path, parameter.name];
    const field = schemaObject(properties?.[parameter.name]);
    const nestedSchema = field?.type === 'array' ? schemaObject(field.items) : field;
    const type = parameter.type === 'enum' && typeof field?.type === 'string' ? field.type : parameter.type;
    return [{ ...parameter, type, path: fieldPath }, ...parameterRows(nestedSchema, fieldPath)];
  });
}

const rows = computed(() => parameterRows(props.schema));
</script>

<template>
  <section :aria-labelledby="headingId">
    <AcornContentSection :body-surface="view === 'table' && rows.length ? 'framed' : 'plain'">
      <AcornHeading slot="heading" size="sm"><h3 :id="headingId">Parameters</h3></AcornHeading>
      <AcornButtonGroup v-if="schema" slot="actions" treatment="connected" size="sm" aria-label="Parameter reference format">
        <AcornButton :variant="view === 'table' ? 'secondary' : 'ghost'" size="icon-sm">
          <button type="button" aria-label="Parameters table" title="Parameters table"
            :aria-pressed="view === 'table'" :aria-controls="referenceId" @click="view = 'table'">
            <AppIcon name="action.view-table" data-acorn-button-icon="start" />
          </button>
        </AcornButton>
        <AcornButton :variant="view === 'schema' ? 'secondary' : 'ghost'" size="icon-sm">
          <button type="button" aria-label="JSON schema" title="JSON schema"
            :aria-pressed="view === 'schema'" :aria-controls="referenceId" @click="view = 'schema'">
            <AppIcon name="action.view-json" data-acorn-button-icon="start" />
          </button>
        </AcornButton>
      </AcornButtonGroup>
      <div :id="referenceId">
        <AcornLoadingIndicator v-if="loading" aria-hidden="true" />
        <AcornText v-if="loading" size="sm" role="status"><p>Loading parameter information…</p></AcornText>
        <AcornInlineAlert v-else-if="error" tone="critical" announcement="polite">
          <div data-acorn-inline-alert-message>{{ error }}</div>
          <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('retry')">Retry parameter lookup</button></AcornButton></div>
        </AcornInlineAlert>
        <AcornCodeViewer v-else-if="view === 'schema'" :content="schemaJson" label="Tool input schema"
          language="json" wrap :line-numbers="false" />
        <AcornTable v-else-if="rows.length" class="parameter-table" variant="summary" density="compact">
          <table v-responsive-columns="tableColumns.toolParameters" :aria-labelledby="headingId">
            <colgroup><col /><col class="parameter-type-column" /></colgroup>
            <tbody>
              <tr v-for="row in rows" :key="JSON.stringify(row.path)">
                <th scope="row" :aria-label="row.path.length > 1 ? row.path.join('.') + (row.required ? ', required' : '') : undefined">
                  <div class="parameter-field" :style="{ '--parameter-depth': Math.min(row.path.length - 1, 3) }">
                    <div class="parameter-identity">
                      <AcornText v-if="row.path.length > 1" size="xs" tone="secondary" aria-hidden="true"><span>↳</span></AcornText>
                      <AcornText size="sm" class="parameter-name"><span>{{ row.name }}</span></AcornText>
                      <AcornBadge v-if="row.required" presentation="inline" tone="danger" role="img"
                        aria-label="Required" :aria-hidden="row.path.length > 1 ? 'true' : undefined">*</AcornBadge>
                    </div>
                    <AcornText v-if="row.path.length === 1 && row.description" size="sm" tone="secondary">
                      <span>{{ row.description }}</span>
                    </AcornText>
                  </div>
                </th>
                <td class="parameter-type-cell" :aria-label="'Type: ' + row.type">
                  <AcornText size="sm" tone="secondary" class="parameter-type"><span>{{ row.type }}</span></AcornText>
                </td>
              </tr>
            </tbody>
          </table>
        </AcornTable>
        <AcornText v-else size="sm" tone="secondary">
          <p>{{ schema ? 'This tool has no input parameters.' : 'Parameter information is unavailable for this tool.' }}</p>
        </AcornText>
      </div>
    </AcornContentSection>
  </section>
</template>

<style scoped>
.parameter-table table {
  table-layout: fixed;
  inline-size: 100%;
}

.parameter-type-column { inline-size: 26%; }

.parameter-field, .parameter-type-cell { padding-block: var(--acorn-space-xs); }

.parameter-field {
  display: grid;
  gap: var(--acorn-space-xs);
  padding-inline-start: calc(var(--acorn-space-xs) + var(--parameter-depth) * var(--acorn-space-md));
}

.parameter-identity {
  display: flex;
  align-items: baseline;
  gap: var(--acorn-space-xs);
}

.parameter-name {
  min-inline-size: 0;
}

.parameter-type-cell {
  vertical-align: top;
  text-align: end;
}

.parameter-type-cell { padding-inline-end: var(--acorn-space-xs); }
</style>
