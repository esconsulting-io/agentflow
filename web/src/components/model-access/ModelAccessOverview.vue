<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../tables/responsive-columns';
import { computed, ref } from 'vue';
import AppIcon from '../AppIcon.vue';
import TableRecordIdentity from '../tables/TableRecordIdentity.vue';
import { AcornEmptyState, AcornInformationList, AcornStack, AcornTable } from '@esconsulting-io/acorn-ui-vue';
import SettingsSection from '../settings/SettingsSection.vue';
import { externalProviderRows, modelProviderRows, providerOptions, platformChatModels, platformChatEligible } from '../../lib/model-access';
import type { ModelAccessConfiguration, ModelAccessCatalog } from '../../lib/model-access';

const props = defineProps<{
  config: ModelAccessConfiguration;
  catalog: ModelAccessCatalog;
  selectedProvider?: string | null;
  providerDisabled?: boolean;
}>();

const emit = defineEmits<{ openProvider: [id: string, source: HTMLButtonElement] }>();
const providerSort = ref<{ key: 'name' | 'status' | 'models'; direction: 1 | -1 } | null>(null);
const externalSort = ref<{ key: 'name' | 'tenant' | 'platform'; direction: 1 | -1 } | null>(null);

function rowClick(event: MouseEvent, id: string) {
  if (props.providerDisabled || (event.target as HTMLElement).closest('button,a,input')) return;
  const button = (event.currentTarget as HTMLTableRowElement).querySelector('button');
  if (button) emit('openProvider', id, button);
}

function changeSort<T extends string>(current: { key: T; direction: 1 | -1 } | null, key: T): { key: T; direction: 1 | -1 } | null {
  return current?.key === key ? (current.direction === 1 ? { key, direction: -1 } : null) : { key, direction: 1 };
}

function sorted<T>(rows: T[], sort: { key: keyof T; direction: 1 | -1 } | null): T[] {
  return sort ? [...rows].sort((a, b) => String(a[sort.key]).localeCompare(String(b[sort.key]), undefined, { numeric: true, sensitivity: 'base' }) * sort.direction) : rows;
}

const providers = computed(() => sorted(modelProviderRows(props.config, props.catalog), providerSort.value));
const external = computed(() => sorted(externalProviderRows(props.config), externalSort.value));
const platform = computed(() => props.config.mode === 'platform');
const providerColumns = computed(() => [
  { key: 'name' as const, label: 'Name' },
  { key: 'status' as const, label: platform.value ? 'Access' : 'Key' },
  { key: 'models' as const, label: 'Models' },
]);
const externalColumns = [
  { key: 'name' as const, label: 'Provider' },
  { key: 'tenant' as const, label: 'Tenant key' },
  { key: 'platform' as const, label: 'Platform key' },
];
const facts = computed(() => platform.value ? [
  ['Providers active', providerOptions(props.config).filter(provider => !props.config.disabled_providers.includes(provider.provider)).length],
  ['Models available', platformChatModels(props.catalog).filter(model => platformChatEligible(model) && props.config.enabled_models.includes(model.id) && !props.config.disabled_providers.includes(model.provider)).length],
] : [
  ['Provider keys configured', props.config.configurations.filter(item => item.provider_type !== 'external' && item.has_custom_key).length],
  ['Models allowed', new Set(props.config.allowed_models).size],
]);
</script>

<template>
  <SettingsSection variant="card" title="Providers" heading-id="model-provider-heading" :heading-tab-index="-1" :heading-level="3">
    <AcornStack>
      <AcornInformationList>
        <dl aria-label="Provider availability summary">
          <div v-for="[label, value] in facts" :key="label"><dt>{{ label }}</dt><dd>{{ value }}</dd></div>
        </dl>
      </AcornInformationList>
      <AcornTable identity-size="compact" class="model-access-provider-table">
        <table v-responsive-columns="tableColumns.modelProviders" aria-label="Model providers">
          <thead>
            <tr>
              <th v-for="column in providerColumns" :key="column.key" scope="col" :data-acorn-table-numeric="column.key === 'models' ? '' : undefined" :aria-sort="providerSort?.key === column.key ? (providerSort.direction === 1 ? 'ascending' : 'descending') : 'none'">
                <button type="button" data-acorn-table-header-action :aria-label="`Sort by ${column.label}`" @click="providerSort = changeSort(providerSort, column.key)">{{ column.label }}<AppIcon :name="providerSort?.key === column.key ? (providerSort.direction === 1 ? 'action.sort-asc' : 'action.sort-desc') : 'action.sort'" /></button>
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!providers.length"><td colspan="3"><AcornEmptyState :value="{ heading: 'No providers available', headingLevel: 3 }" /></td></tr>
            <!-- eslint-disable-next-line acorn/no-click-only-element -- TableRecordIdentity provides a named native button for keyboard activation; row clicking is its pointer shortcut. -->
            <tr v-for="row in providers" :key="row.id" :aria-selected="selectedProvider === row.id" :data-acorn-table-clickable="providerDisabled ? undefined : ''" @click="rowClick($event, row.id)">
              <th scope="row"><TableRecordIdentity :name="row.name" icon="page.model-access" :action-label="`Open ${row.name}`" :disabled="providerDisabled" @activate="emit('openProvider', row.id, $event.currentTarget as HTMLButtonElement)" /></th>
              <td>{{ row.status }}</td>
              <td data-acorn-table-numeric>{{ row.models }}</td>
            </tr>
          </tbody>
        </table>
      </AcornTable>
      <slot />
    </AcornStack>
  </SettingsSection>

  <SettingsSection v-if="!platform && external.length" variant="card" title="External Provider Keys" :heading-level="3">
    <AcornTable identity-size="compact" class="model-access-provider-table">
      <table v-responsive-columns="tableColumns.providerKeys" aria-label="External Provider Keys">
        <thead>
          <tr>
            <th v-for="column in externalColumns" :key="column.key" scope="col" :aria-sort="externalSort?.key === column.key ? (externalSort.direction === 1 ? 'ascending' : 'descending') : 'none'">
              <button type="button" data-acorn-table-header-action :aria-label="`Sort by ${column.label}`" @click="externalSort = changeSort(externalSort, column.key)">{{ column.label }}<AppIcon :name="externalSort?.key === column.key ? (externalSort.direction === 1 ? 'action.sort-asc' : 'action.sort-desc') : 'action.sort'" /></button>
            </th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in external" :key="row.id"><th scope="row"><TableRecordIdentity :name="row.name" icon="page.model-access" /></th><td>{{ row.tenant }}</td><td>{{ row.platform }}</td></tr>
        </tbody>
      </table>
    </AcornTable>
  </SettingsSection>
</template>

<style scoped>
.model-access-provider-table :is([data-acorn-table-header-action], td) {
  overflow-wrap: normal;
}
</style>
