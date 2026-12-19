<script setup lang="ts">
import { AcornInformationList, AcornText } from '@esconsulting-io/acorn-ui-vue';
import type { DetailRow } from './records';

defineProps<{ rows: readonly DetailRow[]; stacked?: boolean; flush?: boolean }>();
defineSlots<{ value(props: { row: DetailRow }): unknown; help(props: { row: DetailRow }): unknown }>();
</script>

<template>
  <AcornInformationList separators="none" value-width="full" class="object-information"
    :class="{ 'object-information-stacked': stacked, 'object-information-flush': flush }">
    <dl>
      <div v-for="row in rows" :key="row.key" class="object-row"
        :class="{ 'object-row-control': row.controlId && !stacked && !flush, 'object-row-multiline': row.maxLines && !stacked }">
        <dt>
          <component :is="row.controlId ? 'label' : 'span'" class="object-term" :for="row.controlId">
            <AcornText size="md" class="object-label">
              <span :id="row.controlId ? row.controlId + '-label' : undefined">{{ row.label }}</span>
            </AcornText>
          </component>
          <slot name="help" :row="row" />
        </dt>
        <dd>
          <slot name="value" :row="row">
            <div class="object-value">
              <AcornText size="md" :max-lines="row.maxLines"><span>{{ row.value || '—' }}</span></AcornText>
            </div>
          </slot>
        </dd>
      </div>
    </dl>
  </AcornInformationList>
</template>

<style scoped>
acorn-information-list.object-information > dl > div.object-row {
  grid-template-columns: minmax(0, min(var(--acorn-form-field-label-inline-size), 40%)) minmax(0, 1fr);
}

acorn-information-list.object-information-stacked > dl > div.object-row {
  grid-template-columns: minmax(0, 1fr);
  padding-block: 0;
}

.object-information-flush > dl {
  display: grid;
  row-gap: var(--acorn-space-lg);
}

acorn-information-list.object-information-flush > dl > div.object-row {
  padding-block: 0;
}

.object-label {
  --acorn-text-font-weight: var(--acorn-form-field-label-font-weight);
}

.object-term { display: block; }

.object-label, .object-value {
  box-sizing: border-box;
  display: flex;
  align-items: center;
}

.object-row-control .object-label {
  min-block-size: var(--acorn-form-control-md-min-block-size);
}

.object-value {
  padding-inline: var(--acorn-form-control-md-padding-inline);
  white-space: pre-wrap;
}

.object-information-stacked .object-value { padding-inline: 0; }

.object-row-control.object-row-multiline .object-label {
  align-items: flex-start;
  padding-block: var(--acorn-form-control-multiline-padding-block);
}
</style>
