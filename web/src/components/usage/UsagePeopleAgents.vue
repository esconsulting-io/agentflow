<script setup lang="ts">
import{computed}from'vue';import{AcornContentSection,AcornStack}from'@esconsulting-io/acorn-ui-vue';import{AcornHeading}from'../AcornTypography';
import{usageHasActivity}from'../../lib/usage-normalization';import{AcornText}from'../AcornTypography';
import UsageTable from'./UsageTable.vue';import{usageColumns,usageDisplayRows}from'../../lib/usage-tables';import type{UsageMetrics,UsageHost}from'../../lib/usage';
const props=defineProps<{metrics:UsageMetrics;presentation:UsageHost['presentation'];loading:boolean}>();
const hasActivity=computed(()=>usageHasActivity(props.metrics));
const groups=computed(()=>[
 {id:'user' as const,label:'By user',rows:usageDisplayRows(props.metrics.by_user,'user',props.presentation),columns:usageColumns('user',props.presentation),empty:hasActivity.value?'User detail is unavailable for recorded activity.':'No user usage yet.'},
 {id:'agent' as const,label:'By agent',rows:usageDisplayRows(props.metrics.by_agent,'agent',props.presentation),columns:usageColumns('agent',props.presentation),empty:hasActivity.value?'Agent detail is unavailable for recorded activity.':'No agent usage yet.'},
]);
</script>
<template><AcornStack><AcornText v-if="hasActivity" size="sm" tone="secondary"><p>Breakdown rows may cover less activity than the totals.</p></AcornText><section v-for="group in groups" :key="group.id" role="region" :aria-label="group.label"><AcornContentSection body-surface="framed"><AcornHeading slot="heading" size="md"><h2>{{group.label}}</h2></AcornHeading><UsageTable :rows="group.rows" :columns="group.columns" :label="group.label" :presentation="presentation" :loading="loading" :empty-message="group.empty"/></AcornContentSection></section></AcornStack></template>
