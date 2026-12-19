<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../tables/responsive-columns';
import CollectionLoadingAnnouncement from "../tables/CollectionLoadingAnnouncement.vue";
import CollectionLoadingState from "../tables/CollectionLoadingState.vue";
import { computed, ref } from 'vue';
import { AcornBadge, AcornButton, AcornCollection, AcornStack, AcornSwitch, AcornTable } from '@esconsulting-io/acorn-ui-vue';
import type { AcornCollectionRef, CollectionActionRequestDetail, CollectionQueryRequestDetail, CollectionRowActivateRequestDetail, CollectionValue } from '@esconsulting-io/acorn-ui-vue';
import { AcornText } from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import TableRecordIdentity from '../tables/TableRecordIdentity.vue';
import type { MentionProvider, MentionsSort, MentionsSortField, MentionTypeSummary } from '../../lib/mentions-repository';
import { mentionProviderLabel } from '../../lib/mentions-repository';
import type { MentionAvailability } from '../../lib/mentions-availability';

const props = defineProps<{ rows: MentionTypeSummary[]; providers: MentionProvider[]; state: 'loading' | 'ready' | 'error'; query: string; sort: MentionsSort; availability?: MentionAvailability; activeId?: string; createReason?: string }>();
const emit = defineEmits<{ query: [value: string]; sort: [field: MentionsSortField]; retry: []; select: [row: MentionTypeSummary, source: HTMLElement]; create:[source:HTMLElement] }>();
const collection = ref<AcornCollectionRef | null>(null);
defineExpose({ focus: () => collection.value?.element?.focus({ preventScroll: true }) });
const columns: { field: MentionsSortField; label: string }[] = [{ field: 'label', label: 'Name' }, { field: 'description', label: 'Description' }, { field: 'trigger', label: 'Trigger' }, { field: 'provider', label: 'Provider' }];
const createDisabledReason=computed(()=>props.state==='loading'?'Wait for mention types to finish loading.':props.createReason??'Mention type creation is unavailable in this workspace.');
const value = computed<CollectionValue>(() => ({ title: 'Mentions', headingLevel: 2, rowActivation: true,
  description:'Definitions and availability apply across this tenant.',
  search: { query: props.query, label: 'Search mention types', disabled: props.state === 'loading' },
  ...(props.state === 'ready' && !props.rows.length ? { result: { state: props.query.trim() ? 'no-results' as const : 'empty' as const,
    heading: props.query.trim() ? 'No matching mention types found' : 'No mention types available',
    description: props.query.trim() ? 'Adjust your search to broaden the results.' : 'Mention types will appear here once configured.' } } : {}),
  primaryAction: { id: 'create', label: 'New mention', disabled: props.state!=='ready'||Boolean(createDisabledReason.value), ...(createDisabledReason.value?{disabledReason:createDisabledReason.value}:{}) } }));
function createRequested(event:CustomEvent<CollectionActionRequestDetail>){
  if(event.detail.id!=='create'||props.state!=='ready'||props.createReason!=='')return;
  let source:Element|null=document.activeElement;while(source?.shadowRoot?.activeElement)source=source.shadowRoot.activeElement;
  if(source instanceof HTMLElement)emit('create',source);
}
function queryChanged(event: CustomEvent<CollectionQueryRequestDetail>) { if (props.state === 'ready') emit('query', event.detail.query); }
function ariaSort(field: MentionsSortField) { return props.sort?.field === field ? props.sort.direction === 'asc' ? 'ascending' : 'descending' : 'none'; }
function rowActivated(event: CustomEvent<CollectionRowActivateRequestDetail>) {
  const row = props.rows.find(item => item.id === event.detail.id);
  if (row && props.state === 'ready') emit('select', row, event.detail.row);
}
function recoverAvailability(row: MentionTypeSummary, event: Event, action: 'check'|'retry') {
  const source=event.currentTarget as HTMLElement;
  if(source.contains(document.activeElement)) source.closest('tr')?.focus({preventScroll:true});
  void props.availability?.[action](row);
}
</script>

<template>
  <AcornStack>
    <div v-if="state === 'error'" class="mention-recovery">
      <AcornText size="sm" role="alert"><p>Couldn’t load mention types.</p></AcornText>
      <AcornButton variant="secondary" size="sm"><button type="button" @click="emit('retry')">Retry mention types</button></AcornButton>
    </div>
    <AcornCollection v-else ref="collection" :value="value" @collection-query-request="queryChanged" @collection-clear-request="emit('query', '')" @collection-row-activate-request="rowActivated" @collection-action-request="createRequested">
      <AcornTable class="mention-types-table-viewport" identity-size="compact" row-dividers="header-only">
        <table v-responsive-columns="tableColumns.mentions" aria-label="Mention types" :aria-busy="state === 'loading'" class="mention-types-table" :class="{ 'mention-types-populated': state === 'ready' && rows.length > 0 }">
          <colgroup><col class="mention-identity-column" /><col class="mention-description-column" /><col /><col /><col /></colgroup>
          <thead><tr>
            <th v-for="column in columns" :key="column.field" scope="col" :aria-sort="ariaSort(column.field)">
              <button type="button" data-acorn-table-header-action :disabled="state !== 'ready'" @click="emit('sort', column.field)">{{ column.label }}<AppIcon :name="sort?.field === column.field ? sort.direction === 'asc' ? 'action.sort-asc' : 'action.sort-desc' : 'action.sort'" /></button>
            </th>
            <th scope="col">Enabled</th>
          </tr></thead>
          <tbody>
            <tr v-if="state === 'loading'"><td colspan="5"><CollectionLoadingState decorative message="Loading mention types…" /></td></tr>
            <tr v-for="row in state === 'ready' ? rows : []" :key="row.id" :data-acorn-collection-row="row.id">
              <th scope="row"><TableRecordIdentity :name="row.label" icon="page.mentions" :record-icon="row" :action-label="`View ${row.label} details`" :description="row.description" @activate="emit('select', row, $event.currentTarget as HTMLElement)" /></th>
              <td><span data-acorn-table-description>{{ row.description || '—' }}</span></td>
              <td><code>{{ row.trigger }}</code></td>
              <td>{{ mentionProviderLabel(row, providers) }}</td>
              <td><AcornStack align="start" class="mention-availability">
                <AcornBadge v-if="!availability" :tone="row.enabled ? 'success' : 'neutral'" size="sm">{{ row.enabled ? 'Enabled' : 'Disabled' }}</AcornBadge>
                <AcornStack v-else direction="inline" align="start">
                <AcornSwitch size="sm"><input type="checkbox" role="switch" :aria-label="`Enable ${row.label}`" :checked="availability.displayed(row)" :disabled="Boolean(availability.reason(row))" :aria-describedby="availability.reason(row) ? `mention-availability-${row.id}` : undefined" @click.stop @keydown.stop @change="availability.set(row, ($event.target as HTMLInputElement).checked)" /></AcornSwitch>
                </AcornStack>
                <AcornText v-if="availability?.entry(row)" size="sm" :role="activeId===row.id ? undefined : ['pending','checking'].includes(availability.entry(row)!.phase) ? 'status' : 'alert'"><p :id="`mention-availability-${row.id}`">{{ availability.entry(row)!.message }}</p></AcornText>
                <AcornText v-else-if="availability?.reason(row)" tone="secondary"><p :id="`mention-availability-${row.id}`">{{ availability.reason(row) }}</p></AcornText>
                <AcornButton v-if="availability?.entry(row)?.phase === 'error'" variant="secondary" size="sm"><button type="button" @click.stop="recoverAvailability(row,$event,'retry')" @keydown.stop>Retry availability change</button></AcornButton>
                <AcornButton v-if="availability?.entry(row)?.phase === 'unconfirmed'" variant="secondary" size="sm"><button type="button" @click.stop="recoverAvailability(row,$event,'check')" @keydown.stop>Check saved state</button></AcornButton>
              </AcornStack></td>
            </tr>
          </tbody>
        </table>
      </AcornTable>
    </AcornCollection>
    <CollectionLoadingAnnouncement :loading="state==='loading'" message="Loading mention types…" />
  </AcornStack>
</template>

<style scoped>
.mention-recovery { display: flex; flex-direction: column; align-items: flex-start; gap: var(--acorn-space-md); }
.mention-types-table-viewport { max-inline-size: 100%; min-inline-size: 0; overflow-x: auto; }
.mention-types-table { inline-size: 100%; }
.mention-identity-column { inline-size: 24%; }
.mention-description-column { inline-size: 38%; }
.mention-types-populated :is(th, td):nth-child(1) { min-inline-size: 12rem; }
.mention-types-populated :is(th, td):nth-child(2) { min-inline-size: 16rem; }
.mention-types-populated :is(th, td):nth-child(3) { min-inline-size: 4rem; }
.mention-types-populated :is(th, td):nth-child(4) { min-inline-size: 9rem; }
.mention-types-populated :is(th, td):nth-child(5) { min-inline-size: 6rem; }
.mention-availability { min-inline-size:12rem; max-inline-size:16rem; white-space:normal; }
</style>
