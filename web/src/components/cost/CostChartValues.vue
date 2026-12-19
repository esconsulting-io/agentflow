<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../tables/responsive-columns';
import { AcornTable } from '@esconsulting-io/acorn-ui-vue';
import type { ChartValue } from '@esconsulting-io/acorn-ui-vue';
import { costReportMoney } from '../../lib/cost-report-formatting';
import { costCount } from '../../lib/cost';

defineProps<{ value: ChartValue; label: string; rowHeading: string; unit?: 'tokens' }>();
</script>

<template>
  <AcornTable variant="summary" density="compact">
    <table v-responsive-columns="tableColumns.costValues" :aria-label="label">
      <thead><tr>
        <th scope="col">{{ rowHeading }}</th>
        <th v-for="series in value.series" :key="series.id" scope="col" data-acorn-table-numeric>{{ series.label }}</th>
      </tr></thead>
      <tbody>
        <tr v-for="row in value.data" :key="row.id">
          <th scope="row">{{ row.label }}</th>
          <td v-for="series in value.series" :key="series.id" data-acorn-table-numeric>{{ unit === 'tokens' ? costCount(row.values[series.id]) : costReportMoney(row.values[series.id]) }}</td>
        </tr>
      </tbody>
    </table>
  </AcornTable>
</template>
