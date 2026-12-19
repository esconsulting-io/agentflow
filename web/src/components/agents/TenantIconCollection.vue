<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { AcornCollection, AcornTable } from '@esconsulting-io/acorn-ui-vue';
import type { CollectionValue } from '@esconsulting-io/acorn-ui-vue';
import type { TenantIcon } from '../../lib/tenant-icons';
import AppIcon from '../AppIcon.vue';
import TableRecordIdentity from '../tables/TableRecordIdentity.vue';

const props = defineProps<{
  icons: TenantIcon[];
  thumbnails: Record<string, string>;
  activeId: string;
  disabled: boolean;
}>();
const emit = defineEmits<{ inspect: [id: string, source: HTMLElement] }>();
const query = ref('');
const matches = computed(() => {
  const search = query.value.trim().toLowerCase();
  return props.icons.filter(icon => icon.name.toLowerCase().includes(search));
});
watch(() => props.icons.length, (count, previous) => { if (count > previous) query.value = ''; });
const collection = computed<CollectionValue>(() => ({
  title: 'Custom tenant icons', placement: 'embedded', header: 'hidden', headingLevel: 3,
  search: { query: query.value, label: 'Search tenant icons', disabled: props.disabled },
  showClearFilters: false,
  result: matches.value.length ? undefined : props.icons.length
    ? { state: 'no-results', heading: 'No matching icons', description: 'Try a different name or clear the search.' }
    : { state: 'empty', heading: 'No custom icons yet', description: 'Upload a PNG or SVG to share it with this tenant.' },
}));
</script>

<template>
  <AcornCollection :value="collection" @collection-query-request="query = $event.detail.query"
    @collection-clear-request="query = ''" @collection-row-activate-request="emit('inspect', $event.detail.id, $event.detail.row)">
    <AcornTable identity-size="compact" row-dividers="header-only">
      <table aria-label="Custom tenant icons">
        <thead><tr><th scope="col">Name</th><th scope="col" aria-label="Details"></th></tr></thead>
        <tbody>
          <tr v-for="icon in matches" :key="icon.id" :data-acorn-collection-row="icon.id"
            :aria-selected="icon.id === activeId">
            <th scope="row">
              <TableRecordIdentity :name="icon.name" :action-label="'View ' + icon.name" :disabled="disabled"
                @activate="emit('inspect', icon.id, $event.currentTarget as HTMLElement)">
                <template #icon>
                  <span data-acorn-table-icon aria-hidden="true">
                    <img v-if="thumbnails[icon.id]" :src="thumbnails[icon.id]" alt="" draggable="false">
                    <AppIcon v-else name="page.agents" />
                  </span>
                </template>
              </TableRecordIdentity>
            </th>
            <td><AppIcon name="navigation.expand" /></td>
          </tr>
        </tbody>
      </table>
    </AcornTable>
  </AcornCollection>
</template>

<style scoped>
table { table-layout: fixed; inline-size: 100%; }
th:last-child { inline-size: 3rem; }
td { text-align: end; }
img { inline-size: 100%; block-size: 100%; object-fit: contain; }
</style>
