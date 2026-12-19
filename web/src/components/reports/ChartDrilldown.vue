<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../tables/responsive-columns';
import { computed, ref, watch } from "vue";
import { AcornPagination, AcornStack, AcornTable } from "@esconsulting-io/acorn-ui-vue";
import type { ChartValue } from "@esconsulting-io/acorn-ui-vue";

const props = defineProps<{
  value: ChartValue;
  label: string;
  rowHeading: string;
  numberFormat?: Intl.NumberFormatOptions;
  pageSize: number;
  paginated: boolean;
}>();

const page = ref(1);
const format = computed(() => new Intl.NumberFormat("en-US", props.numberFormat));
const pageCount = computed(() => Math.ceil(props.value.data.length / props.pageSize));
const rows = computed(() => props.paginated
  ? props.value.data.slice((page.value - 1) * props.pageSize, page.value * props.pageSize)
  : props.value.data);

watch(() => [props.value, props.pageSize, props.paginated], () => { page.value = 1; });

function display(value: number | null | undefined) {
  return value == null ? "—" : format.value.format(value);
}
</script>

<template>
  <AcornStack>
    <AcornTable variant="summary" density="compact">
      <table v-responsive-columns="tableColumns.trend" :aria-label="label">
        <thead><tr>
          <th scope="col">{{ rowHeading }}</th>
          <th v-for="series in value.series" :key="series.id" scope="col" data-acorn-table-numeric>{{ series.label }}</th>
        </tr></thead>
        <tbody>
          <tr v-for="row in rows" :key="row.id">
            <th scope="row">{{ row.label }}</th>
            <td v-for="series in value.series" :key="series.id" data-acorn-table-numeric>{{ display(row.values[series.id]) }}</td>
          </tr>
        </tbody>
      </table>
    </AcornTable>
    <AcornPagination
      v-if="paginated && pageCount > 1"
      :page="page" :page-count="pageCount" :label="`${label} pages`" size="xs" hide-summary
      @pagination-page-request="page = $event.detail.page"
    />
  </AcornStack>
</template>
