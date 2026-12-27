<script setup lang="ts">
import { computed, ref } from 'vue';
import {
  AcornCard, AcornEmptyState, AcornDataTable, AcornHeading, AcornInput, AcornSearchInput, AcornStack, AcornText,
  type AcornDataTableInstance, type DataTableSort, type DataTableValue,
} from '@es-agentflow/acorn-ui-vue';

interface Entry { name: string; value: string; detail: string }
const props = defineProps<{ summary: string; rows: Entry[]; variant: 'fields' | 'evidence'; title?: string }>();
const evidence = computed(() => props.variant === 'evidence');
const searchLabel = computed(() => evidence.value ? 'Search evidence' : 'Search fields');
type Row = Entry & { key: string };
const EntriesTable = AcornDataTable as new () => AcornDataTableInstance<Row>;
const single = computed(() => props.rows.length === 1 ? props.rows[0] : undefined);
const query = ref('');
const sort = ref<DataTableSort | null>(null);
const table = computed<DataTableValue<Row>>(() => {
  const term = query.value.trim().toLowerCase();
  const rows = props.rows.map((entry, i) => ({ ...entry, key: String(i) }))
    .filter(row => [row.name, row.value, row.detail].some(value => value.toLowerCase().includes(term)));
  if (sort.value) {
    const key = sort.value.columnId === 'name' ? 'name' : 'value';
    const direction = sort.value.direction === 'asc' ? 1 : -1;
    rows.sort((a, b) => direction * a[key].localeCompare(b[key], undefined, { numeric: true }));
  }
  return {
    label: evidence.value ? 'Evidence' : 'Fields', captionVisibility: 'visually-hidden', rows, rowKey: row => row.key,
    sort: sort.value, rowDividers: 'all', emptyMessage: evidence.value ? 'No matching evidence' : 'No matching fields',
    columns: [
      { id: 'name', label: evidence.value ? 'Indicator' : 'Field', value: row => row.name, identity: true, sortable: true },
      { id: 'value', label: evidence.value ? 'Value' : 'Type', value: row => row.value, alignment: 'end', sortable: true },
    ],
  };
});
</script>

<template>
  <AcornCard>
    <AcornStack class="reference" :class="{ evidence }">
      <AcornStack v-if="evidence" class="field">
        <AcornHeading v-if="title" size="lg"><h3>{{ title }}</h3></AcornHeading>
        <AcornText><p>{{ summary }}</p></AcornText>
      </AcornStack>
      <AcornHeading v-else size="lg"><h3>{{ summary }}</h3></AcornHeading>
      <AcornSearchInput v-if="rows.length > 5" clear-label="Clear search">
        <AcornInput><input v-model="query" role="searchbox" type="text" :placeholder="searchLabel" :aria-label="searchLabel" /></AcornInput>
      </AcornSearchInput>
      <AcornStack v-if="single" class="field">
        <AcornHeading size="md"><h4>{{ single.name }}</h4></AcornHeading>
        <AcornText v-if="evidence"><p>{{ single.value }}</p></AcornText>
        <AcornText v-else size="sm" tone="secondary"><span>{{ single.value }}</span></AcornText>
        <AcornText v-if="single.detail" :tone="evidence ? 'secondary' : undefined" :size="evidence ? 'sm' : undefined"><p>{{ single.detail }}</p></AcornText>
      </AcornStack>
      <EntriesTable v-else-if="rows.length" :value="table" @data-table-sort-request="sort = $event.detail">
        <template #cell="{ row, columnId }">
          <AcornStack v-if="columnId === 'name'" class="field">
            <AcornHeading size="md"><h4><template v-for="(part, i) in row.name.split(/(?<=_)/)" :key="i"><wbr v-if="i" />{{ part }}</template></h4></AcornHeading>
            <AcornText v-if="row.detail" size="sm" tone="secondary"><span data-acorn-table-description>{{ row.detail }}</span></AcornText>
          </AcornStack>
          <AcornText v-else size="sm"><span>{{ row.value }}</span></AcornText>
        </template>
      </EntriesTable>
      <AcornEmptyState v-else :value="{ heading: evidence ? 'No evidence supplied.' : 'No fields available.', headingLevel: 4 }" />
    </AcornStack>
  </AcornCard>
</template>

<style scoped>
.reference { --acorn-stack-gap: var(--acorn-space-sm); overflow-wrap: anywhere; }
.evidence { --acorn-stack-gap: var(--acorn-space-md); }
.field { --acorn-stack-gap: var(--acorn-space-xs); }
</style>
