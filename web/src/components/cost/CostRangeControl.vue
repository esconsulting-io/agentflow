<script setup lang="ts">
import {computed,useId} from 'vue';
import {AcornForm,AcornSelect} from '@esconsulting-io/acorn-ui-vue';
import type {SelectChangeRequestDetail,SelectElement} from '@esconsulting-io/acorn-ui-vue';
import {costRanges,isCostRange,type CostRange} from '../../lib/cost';
const props=defineProps<{value:CostRange;disabled:boolean;loading:boolean;scopedCaching?:boolean}>();
const emit=defineEmits<{change:[value:CostRange]}>();
const rangeId=useId();
const options = computed(() => props.scopedCaching ? costRanges.filter(range => range.value !== 'mtd') : costRanges);
function change(event:CustomEvent<SelectChangeRequestDetail>){
 if(props.disabled||!isCostRange(event.detail.value))return;
 (event.currentTarget as SelectElement).value=event.detail.value;
 emit('change',event.detail.value);
}
</script>
<template>
 <div><AcornForm layout="horizontal"><form @submit.prevent>
  <label :for="rangeId" class="sr-only">Cost period</label>
  <span :id="`${rangeId}-scope`" hidden>{{ scopedCaching ? 'Applies to caching in the selected workspace.' : 'Applies to Overview, Breakdown, and Caching.' }}</span>
  <AcornSelect :value="value" controlled @select-change-request="change"><select :id="rangeId" data-acorn-select-control :aria-describedby="`${rangeId}-scope`" :disabled="disabled"><option v-for="range in options" :key="range.value" :value="range.value">{{range.label}}</option></select></AcornSelect>
 </form></AcornForm>
 <span v-if="loading" class="sr-only" role="status">Updating costs…</span>
 </div>
</template>
