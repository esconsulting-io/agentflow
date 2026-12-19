<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref } from 'vue';
import {
  AcornAppLayout, AcornButton, AcornCollection, AcornDataTable, AcornMainContent,
  AcornMainWorkArea, AcornSurfaceHeader, AcornText,
} from '@esconsulting-io/acorn-ui-vue';
import type { AcornCollectionRef, AcornDataTableInstance, CollectionValue, DataTableValue } from '@esconsulting-io/acorn-ui-vue';
import TableRecordIdentity from '../../src/components/tables/TableRecordIdentity.vue';
import ObjectDetailDrawer from './ObjectDetailDrawer.vue';
import { catalogs } from './records';
import type { DetailRecord } from './records';
import { updateDetails } from './detail-edits';
import type { DetailEdits } from './detail-edits';

const requestedView = new URLSearchParams(window.location.search).get('view');
const catalog = catalogs.find(item => item.key === requestedView) ?? catalogs[0];
const query = ref('');
const selectedId = ref<string | null>(null);
const launcher = ref<HTMLElement | null>(null);
const collectionView = ref<AcornCollectionRef | null>(null);
const savedDetails = reactive<Partial<Record<string, DetailRecord>>>({});
const drafts = reactive<Partial<Record<string, DetailEdits>>>({});
const records = computed(() => catalog.records.map(row => savedDetails[row.id] ?? row));
const selected = computed(() => records.value.find(row => row.id === selectedId.value));
const CatalogTable = AcornDataTable as new () => AcornDataTableInstance<DetailRecord>;

const matches = computed(() => {
  const term = query.value.trim().toLowerCase();
  return records.value.filter(row => `${row.name} ${row.description}`.toLowerCase().includes(term));
});

const collection = computed<CollectionValue>(() => ({
  title: catalog.title,
  headingLevel: 1,
  search: { query: query.value, label: 'Search ' + catalog.title.toLowerCase(), size: 'md' },
  result: matches.value.length ? { state: 'ready' } : {
    state: 'no-results', heading: 'No matching ' + catalog.title.toLowerCase(),
  },
}));

const table = computed<DataTableValue<DetailRecord>>(() => ({
  label: catalog.title,
  columns: [
    { id: 'name', label: 'Name', value: row => row.name, identity: true, minWidth: '11rem', width: '32%', responsivePriority: 'primary' },
    { id: 'description', label: 'Description', value: row => row.description, minWidth: '13rem', responsivePriority: 'secondary' },
  ],
  rows: matches.value,
  rowKey: row => row.id,
  rowActivation: true,
  selectedRowKey: selectedId.value,
  responsive: 'priority',
  caption: 'accessible',
  rowDividers: 'header-only',
}));

function open(row: DetailRecord, source: HTMLElement | null) {
  launcher.value = source;
  selectedId.value = row.id;
}

function saveDetails(edits: DetailEdits) {
  const row = selected.value;
  if (!row) return;
  savedDetails[row.id] = updateDetails(row, edits);
}

function close() {
  const id = selectedId.value;
  selectedId.value = null;
  requestAnimationFrame(() => {
    if (document.activeElement !== document.body) return;
    const opener = id && document.getElementById(id);
    if (opener) opener.focus({ preventScroll: true });
    else collectionView.value?.element?.focusHeading({ preventScroll: true });
  });
}

onMounted(async () => {
  if (!requestedView) return;
  await nextTick();
  const first = catalog.records[0];
  open(first, document.getElementById(first.id));
});
</script>

<template>
  <AcornAppLayout class="drawer-prototype">
    <AcornMainWorkArea variant="shell-navigation" main-content-scroll="auto">
      <template #surface-header>
        <AcornSurfaceHeader>
          <AcornText slot="heading" size="sm"><span>Object detail drawer prototypes</span></AcornText>
          <AcornText slot="actions" size="sm" tone="secondary"><span>Sample data</span></AcornText>
        </AcornSurfaceHeader>
      </template>
      <template #main-content>
        <AcornMainContent>
          <nav aria-label="Drawer examples" class="prototype-views">
            <AcornButton v-for="item in catalogs" :key="item.key" :variant="catalog === item ? 'secondary' : 'ghost'" size="sm">
              <a :href="'?view=' + item.key" :aria-current="catalog === item ? 'page' : undefined">{{ item.name }}</a>
            </AcornButton>
          </nav>
          <AcornCollection ref="collectionView" :value="collection" :aria-label="catalog.title"
            @collection-query-request="query = $event.detail.query" @collection-clear-request="query = ''">
            <CatalogTable :value="table">
              <template #cell="{ row, columnId, value }">
                <TableRecordIdentity v-if="columnId === 'name'" :id="row.id" :name="row.name" :icon="catalog.icon"
                  :action-label="'View ' + row.name + ' details'" @activate="open(row, $event.currentTarget as HTMLElement)" />
                <AcornText v-else size="sm" tone="secondary"><span data-acorn-table-description>{{ value }}</span></AcornText>
              </template>
            </CatalogTable>
          </AcornCollection>
        </AcornMainContent>
      </template>
    </AcornMainWorkArea>
  </AcornAppLayout>
  <ObjectDetailDrawer v-if="selected" :key="selected.id" :record="selected" :icon="catalog.icon"
    :return-focus="launcher" :save-label="'Save ' + catalog.objectName" v-model:draft="drafts[selected.id]" @save="saveDetails" @close="close" />
</template>

<style scoped>
.drawer-prototype { block-size: 100dvh; }

.prototype-views {
  display: flex;
  flex-wrap: wrap;
  gap: var(--acorn-space-xs);
  margin-block-end: var(--acorn-space-xl);
}
</style>
