<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { registerSourceCitation, type SourceCitationValue } from '@es-agentflow/acorn-ui-elements';
import {
  AcornCard, AcornEmptyState, AcornDataTable, AcornHeading, AcornInput, AcornSearchInput, AcornStack, AcornText,
  type AcornDataTableInstance, type DataTableSort, type DataTableValue,
} from '@es-agentflow/acorn-ui-vue';

interface Entry { name: string; value: string; detail: string; sourceUrl?: string }
const props = defineProps<{ summary: string; rows: Entry[]; variant: 'fields' | 'evidence'; title?: string }>();
const evidence = computed(() => props.variant === 'evidence');
const searchLabel = computed(() => evidence.value ? 'Search evidence' : 'Search fields');
type Row = Entry & { key: string; citation?: SourceCitationValue };
registerSourceCitation();

function citation(entry: Entry): SourceCitationValue | undefined {
  const href = entry.sourceUrl ?? entry.detail;
  if (!/^https?:\/\//i.test(href) || /[\s\\]/.test(href) || !URL.canParse(href)) return;
  const url = new URL(href);
  if (url.username || url.password) return;
  return {
    id: href, label: entry.detail.trim() && entry.detail !== href ? entry.detail : url.hostname,
    source: url.hostname, preview: { kind: 'web' }, destination: { kind: 'web', url: href },
  };
}

const entries = computed<Row[]>(() => props.rows.map((entry, i) => ({
  ...entry, key: String(i), citation: evidence.value ? citation(entry) : undefined,
})));
const EntriesTable = AcornDataTable as new () => AcornDataTableInstance<Row>;
const single = computed(() => entries.value.length === 1 ? entries.value[0] : undefined);
const query = ref('');
const searchable = computed(() => props.rows.length >= 9);
watch(searchable, enabled => { if (!enabled) query.value = ''; });
const container = ref<HTMLElement>();
const compact = ref(false);
let observer: ResizeObserver | undefined;
onMounted(() => {
  if (!container.value || typeof ResizeObserver === 'undefined') return;
  observer = new ResizeObserver(([entry]) => {
    if (entry) compact.value = entry.contentRect.width < 480;
  });
  observer.observe(container.value);
});
onBeforeUnmount(() => observer?.disconnect());
const sort = ref<DataTableSort | null>(null);
const table = computed<DataTableValue<Row>>(() => {
  const term = query.value.trim().toLowerCase();
  const rows = entries.value
    .filter(row => [row.name, row.value, row.detail].some(value => value.toLowerCase().includes(term)));
  if (sort.value) {
    const key = sort.value.columnId === 'name' ? 'name' : 'value';
    const direction = sort.value.direction === 'asc' ? 1 : -1;
    rows.sort((a, b) => direction * a[key].localeCompare(b[key], undefined, { numeric: true }));
  }
  const columns: DataTableValue<Row>['columns'] = [
    { id: 'name', label: evidence.value ? 'Indicator' : 'Field', value: row => row.name, identity: true, sortable: true },
    { id: 'value', label: evidence.value ? 'Value' : 'Type', value: row => row.value, alignment: evidence.value ? 'end' : 'start', width: evidence.value ? undefined : '28%', sortable: true },
  ];
  return {
    label: evidence.value ? 'Evidence' : 'Fields', captionVisibility: 'visually-hidden', rows, rowKey: row => row.key,
    sort: compact.value && sort.value?.columnId === 'value' ? null : sort.value, rowDividers: 'all', emptyMessage: evidence.value ? 'No matching evidence' : 'No matching fields',
    columns: compact.value ? columns.slice(0, 1) : columns,
  };
});
</script>

<template>
  <div ref="container" class="reference-container">
    <AcornCard>
      <AcornStack class="reference" :class="{ evidence }">
        <AcornStack v-if="evidence" class="field">
          <AcornHeading v-if="title" size="lg"><h3>{{ title }}</h3></AcornHeading>
          <AcornText><p>{{ summary }}</p></AcornText>
        </AcornStack>
        <AcornHeading v-else size="lg"><h3>{{ summary }}</h3></AcornHeading>
        <AcornSearchInput v-if="searchable" clear-label="Clear search">
          <AcornInput><input v-model="query" role="searchbox" type="text" :placeholder="searchLabel" :aria-label="searchLabel" /></AcornInput>
        </AcornSearchInput>
        <AcornStack v-if="single" class="field">
          <AcornHeading size="md"><h4>{{ single.name }}</h4></AcornHeading>
          <AcornText v-if="evidence"><p>{{ single.value }}</p></AcornText>
          <AcornText v-else size="sm" tone="secondary"><span>{{ single.value }}</span></AcornText>
          <AcornText v-if="single.detail || single.citation" :tone="evidence ? 'secondary' : undefined" :size="evidence ? 'sm' : undefined"><p>
            <component v-if="single.citation" is="acorn-source-citation" data-acorn-inline-citation :value="single.citation" />
            <template v-else>{{ single.detail }}</template>
          </p></AcornText>
        </AcornStack>
        <EntriesTable v-else-if="rows.length" :value="table" @data-table-sort-request="sort = $event.detail">
          <template #cell="{ row, columnId }">
            <AcornStack v-if="columnId === 'name'" class="field">
              <AcornHeading size="md"><h4><template v-for="(part, i) in row.name.split(/(?<=_)/)" :key="i"><wbr v-if="i" />{{ part }}</template></h4></AcornHeading>
              <AcornText v-if="compact" size="sm" :tone="evidence ? undefined : 'secondary'"><span>{{ row.value }}</span></AcornText>
              <AcornText v-if="row.detail || row.citation" size="sm" tone="secondary"><span data-acorn-table-description>
                <component v-if="row.citation" is="acorn-source-citation" data-acorn-inline-citation :value="row.citation" />
                <template v-else>{{ row.detail }}</template>
              </span></AcornText>
            </AcornStack>
            <AcornText v-else size="sm"><span>{{ row.value }}</span></AcornText>
          </template>
        </EntriesTable>
        <AcornEmptyState v-else :value="{ heading: evidence ? 'No evidence supplied.' : 'No fields available.', headingLevel: 4 }" />
      </AcornStack>
    </AcornCard>
  </div>
</template>

<style scoped>
.reference-container { inline-size: 100%; max-inline-size: 48rem; margin-inline: auto; }
.reference-container acorn-search-input { inline-size: min(100%, 24rem); }
.reference { --acorn-stack-gap: var(--acorn-space-2); overflow-wrap: anywhere; }
.evidence { --acorn-stack-gap: var(--acorn-space-4); }
.field { --acorn-stack-gap: var(--acorn-space-1); }
</style>
