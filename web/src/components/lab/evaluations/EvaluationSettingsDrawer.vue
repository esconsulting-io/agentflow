<script setup lang="ts">
import { computed } from "vue";
import { AcornHeading, AcornInformationList, AcornStack, AcornTable, AcornText } from "@es-agentflow/acorn-ui-vue";
import CollectionDetailDrawer from "../../CollectionDetailDrawer.vue";
import DrawerRegion from "../../DrawerRegion.vue";
import { tableColumns, vResponsiveColumns } from "../../tables/responsive-columns";
import { evaluationSettings } from "../../../lib/evaluations/settings";
import { attempts } from "../../../lib/evaluations/state";
import { baselinePosition } from "../../../lib/evaluations/analysis";
import type { Run } from "../../../lib/evaluations/contracts";

const props = defineProps<{ run: Run; label: (position: number) => string }>();
defineEmits<{ close: [] }>();
const columns = computed(() => {
  const unique = new Map(attempts(props.run).map(item => [item.candidate_position, item]));
  const base = baselinePosition(props.run);
  return [...unique.entries()].sort(([a], [b]) => Number(b === base) - Number(a === base) || a - b)
    .map(([position, attempt]) => ({ position, label: props.label(position), values: evaluationSettings(attempt) }));
});
const rows = computed(() => [...new Set(columns.value.flatMap(column => Object.keys(column.values)))]);
</script>
<template>
  <CollectionDetailDrawer label="Compare settings" dismiss-label="Close Compare settings" size="lg" @close="$emit('close')">
    <template #heading><AcornHeading size="sm"><h2 data-acorn-drawer-title tabindex="-1">Compare settings</h2></AcornHeading></template>
    <DrawerRegion>
      <div class="settings">
        <div class="wide">
          <AcornTable row-dividers="all">
            <table v-responsive-columns="tableColumns.settingsRuns" aria-label="Configuration comparison">
              <thead><tr><th scope="col">Setting</th><th v-for="column in columns" :key="column.position" scope="col">{{ column.label }}</th></tr></thead>
              <tbody>
                <tr v-for="row in rows" :key="row">
                  <th scope="row">{{ row }}</th>
                  <td v-for="column in columns" :key="column.position"><AcornText><span>{{ column.values[row] ?? "As saved" }}</span></AcornText></td>
                </tr>
              </tbody>
            </table>
          </AcornTable>
        </div>
        <div class="narrow">
          <AcornStack>
            <AcornStack v-for="column in columns" :key="column.position" gap="--acorn-space-sm">
              <AcornHeading size="md"><h3>{{ column.label }}</h3></AcornHeading>
              <AcornInformationList layout="stacked" separators="none">
                <dl><div v-for="row in rows" :key="row"><dt>{{ row }}</dt><dd>{{ column.values[row] ?? "As saved" }}</dd></div></dl>
              </AcornInformationList>
            </AcornStack>
          </AcornStack>
        </div>
      </div>
    </DrawerRegion>
  </CollectionDetailDrawer>
</template>
<style scoped>
.settings { container-type: inline-size; }
table:has(th:nth-child(4)) { min-inline-size: 41rem; }
table { table-layout: fixed; inline-size: 100%; }
.settings :is(th, td, dd) { white-space: pre-wrap; overflow-wrap: anywhere; vertical-align: top; }
acorn-text { display: block; white-space: pre-wrap; overflow-wrap: anywhere; }
.narrow { display: none; }
@container (width < 36rem) {
  .wide { display: none; }
  .narrow { display: block; }
}
</style>
