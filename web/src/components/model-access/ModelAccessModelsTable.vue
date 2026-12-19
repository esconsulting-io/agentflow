<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../tables/responsive-columns';
import { useId } from 'vue';
import { AcornBadge, AcornButton, AcornModelChip, AcornSwitch, AcornTable } from '@esconsulting-io/acorn-ui-vue';
import { AcornText } from '../AcornTypography';
import { formatModelName } from '../../lib/model-display';

export interface ModelAccessTableRow {
  id: string;
  label: string;
  identifier: string;
  provider?: string;
  vision?: boolean;
  reason?: string;
  enabled?: boolean;
  disabled?: boolean;
}

defineProps<{ label: string; rows: readonly ModelAccessTableRow[]; removalLabel?: string; showAvailability?: boolean }>();
const reasonPrefix = useId();
const emit = defineEmits<{ toggle: [id: string, enabled: boolean]; remove: [id: string, event: MouseEvent] }>();
</script>

<template>
  <AcornTable>
    <table v-responsive-columns="tableColumns.models" :aria-label="label">
      <thead>
        <tr>
          <th scope="col">Model</th>
          <th scope="col">Model ID</th>
          <th v-if="showAvailability" scope="col">Availability</th>
          <th v-if="removalLabel" scope="col" data-acorn-table-actions><span class="sr-only">Actions</span></th>
          <th v-else scope="col" class="model-enabled">Enabled</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(row, index) in rows" :key="row.id">
          <th scope="row">
            <AcornModelChip :model="row.id" :label="formatModelName(row.id, row.label)" :provider="row.provider" presentation="inline" />
            <AcornBadge v-if="row.vision" size="sm" class="model-vision">vision</AcornBadge>
          </th>
          <td>
            <AcornText size="sm" tone="secondary"><p :title="row.identifier === row.id ? undefined : row.id">{{ row.identifier }}</p></AcornText>
          </td>
          <td v-if="showAvailability">
            <AcornText v-if="row.reason" size="sm" tone="secondary"><p :id="`${reasonPrefix}-${index}`" data-acorn-table-description>{{ row.reason }}</p></AcornText>
            <AcornBadge v-else size="sm" tone="success">Available</AcornBadge>
          </td>
          <td v-if="removalLabel" data-acorn-table-actions>
            <AcornButton variant="secondary" size="sm">
              <button type="button" :disabled="row.disabled" :aria-label="`${removalLabel} ${row.id}`" @click="emit('remove', row.id, $event)">Remove selection</button>
            </AcornButton>
          </td>
          <td v-else class="model-enabled">
            <AcornSwitch size="sm">
              <input type="checkbox" role="switch" :aria-label="`${formatModelName(row.id, row.label)} enabled`"
                :aria-describedby="showAvailability && row.reason ? `${reasonPrefix}-${index}` : undefined"
                :checked="row.enabled" :disabled="row.disabled" @change="emit('toggle', row.id, ($event.target as HTMLInputElement).checked)">
            </AcornSwitch>
          </td>
        </tr>
      </tbody>
    </table>
  </AcornTable>
</template>

<style scoped>
.model-enabled { inline-size: 1%; text-align: end; white-space: nowrap; }
.model-vision { margin-inline-start: var(--acorn-space-xs); }
</style>
