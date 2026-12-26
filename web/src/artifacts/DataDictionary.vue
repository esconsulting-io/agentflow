<script setup lang="ts">
import { computed, ref } from 'vue';
import {
  AcornCard, AcornDataTable, AcornHeading, AcornInput, AcornSearchInput, AcornStack, AcornText,
  type AcornDataTableInstance, type DataTableSort, type DataTableValue,
} from '@es-agentflow/acorn-ui-vue';

interface Field { name: string; kind: string; definition: string }
const props = defineProps<{ summary: string; rows: Field[] }>();
type Row = Field & { key: string };
const FieldsTable = AcornDataTable as new () => AcornDataTableInstance<Row>;
const single = computed(() => props.rows.length === 1 ? props.rows[0] : undefined);
const query = ref('');
const sort = ref<DataTableSort | null>(null);
const table = computed<DataTableValue<Row>>(() => {
  const term = query.value.trim().toLowerCase();
  const rows = props.rows.map((field, i) => ({ ...field, key: String(i) }))
    .filter(row => [row.name, row.kind, row.definition].some(value => value.toLowerCase().includes(term)));
  if (sort.value) {
    const key = sort.value.columnId === 'name' ? 'name' : 'kind';
    const direction = sort.value.direction === 'asc' ? 1 : -1;
    rows.sort((a, b) => direction * a[key].localeCompare(b[key]));
  }
  return {
    label: 'Fields', captionVisibility: 'visually-hidden', rows, rowKey: row => row.key,
    sort: sort.value, rowDividers: 'all', emptyMessage: 'No matching fields',
    columns: [
      { id: 'name', label: 'Field', value: row => row.name, identity: true, sortable: true },
      { id: 'kind', label: 'Type', value: row => row.kind, alignment: 'end', sortable: true },
    ],
  };
});
</script>

<template>
  <AcornCard>
    <AcornStack class="dictionary">
      <AcornHeading size="lg"><h3>{{ summary }}</h3></AcornHeading>
      <AcornSearchInput v-if="rows.length > 5" clear-label="Clear search">
        <AcornInput><input v-model="query" role="searchbox" type="text" placeholder="Search fields" aria-label="Search fields" /></AcornInput>
      </AcornSearchInput>
      <AcornStack v-if="single" class="field">
        <AcornHeading size="md"><h4>{{ single.name }}</h4></AcornHeading>
        <AcornText size="sm" tone="secondary"><span>{{ single.kind }}</span></AcornText>
        <AcornText v-if="single.definition"><p>{{ single.definition }}</p></AcornText>
      </AcornStack>
      <FieldsTable v-else-if="rows.length" :value="table" @data-table-sort-request="sort = $event.detail">
        <template #cell="{ row, columnId }">
          <AcornStack v-if="columnId === 'name'" class="field">
            <AcornHeading size="md"><h4><template v-for="(part, i) in row.name.split(/(?<=_)/)" :key="i"><wbr v-if="i" />{{ part }}</template></h4></AcornHeading>
            <AcornText v-if="row.definition" size="sm" tone="secondary"><span data-acorn-table-description>{{ row.definition }}</span></AcornText>
          </AcornStack>
          <AcornText v-else size="sm"><span>{{ row.kind }}</span></AcornText>
        </template>
      </FieldsTable>
      <AcornText v-else tone="secondary"><p>No fields available.</p></AcornText>
    </AcornStack>
  </AcornCard>
</template>

<style scoped>
.dictionary { --acorn-stack-gap: var(--acorn-space-sm); overflow-wrap: anywhere; }
.field { --acorn-stack-gap: var(--acorn-space-xs); }
</style>
