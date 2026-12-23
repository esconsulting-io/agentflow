<script setup lang="ts">
import { AcornInformationList, AcornText } from '@es-agentflow/acorn-ui-vue';
import type { ItemDetailRow } from './item-detail';

defineProps<{ rows: readonly ItemDetailRow[]; stacked?: boolean; flush?: boolean }>();
defineSlots<{ [name: `value-${string}`]: (props: { row: ItemDetailRow }) => unknown }>();
</script>

<template>
  <AcornInformationList :layout="stacked ? 'stacked' : 'list'" separators="none" value-width="full" class="item-information"
    :class="{ 'item-information-stacked': stacked, 'item-information-flush': flush }">
    <dl>
      <div v-for="row in rows" :key="row.key" class="item-row" :class="{ 'item-row-multiline': row.maxLines && !stacked }">
        <dt>
          <component :is="row.controlId ? 'label' : 'span'" class="item-term item-label" :for="row.controlId">
            <AcornText size="md">
              <span :id="row.controlId ? row.controlId + '-label' : undefined">{{ row.label }}</span>
            </AcornText>
          </component>
        </dt>
        <dd>
          <slot :name="`value-${row.key}`" :row="row">
            <div class="item-value">
              <AcornText size="md" expandable expansion="tooltip" :max-lines="row.maxLines"><span>{{ row.value || '—' }}</span></AcornText>
            </div>
          </slot>
        </dd>
      </div>
    </dl>
  </AcornInformationList>
</template>

<style scoped>
acorn-information-list.item-information:not(.item-information-stacked) > dl > div.item-row {
  grid-template-columns: minmax(0, min(var(--acorn-form-field-label-inline-size), 40%)) minmax(0, 1fr);
}

.item-information-flush:not(.item-information-stacked) > dl {
  display: grid;
  row-gap: var(--acorn-space-lg);
}

acorn-information-list.item-information-flush > dl > div.item-row {
  padding-block: 0;
}

.item-term { display: block; }

.item-label, .item-value {
  box-sizing: border-box;
  display: flex;
  align-items: center;
  min-block-size: var(--acorn-form-control-md-min-block-size);
}

.item-value {
  padding-inline: var(--acorn-form-control-md-padding-inline);
  white-space: pre-wrap;
}

.item-information-stacked :is(.item-label, .item-value) {
  min-block-size: 0;
  padding-inline: 0;
}

.item-information-flush :is(.item-label, .item-value) {
  min-block-size: 0;
}

.item-row-multiline :is(.item-label, .item-value) {
  align-items: flex-start;
  padding-block: var(--acorn-form-control-multiline-padding-block);
}

.item-row-multiline .item-value {
  min-block-size: calc(3 * var(--acorn-form-control-md-line-height) + 2 * var(--acorn-form-control-multiline-padding-block) + 2px);
}
</style>
