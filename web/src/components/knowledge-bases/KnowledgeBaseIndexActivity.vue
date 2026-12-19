<script setup lang="ts">
import {computed} from 'vue';
import {AcornInformationList,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import type {KbIndexActivity} from '../../lib/kb-index-activity';
const props=defineProps<{activity:KbIndexActivity;hideContextKey?:string;hideId?:string}>();
const entries=computed(()=>props.activity.entries.value.filter(entry=>entry.contextKey!==props.hideContextKey||entry.before.detail.id!==props.hideId));
</script>
<template><section v-if="entries.length" aria-label="Index recovery activity"><AcornStack><AcornHeading size="sm"><h3>Index recovery activity</h3></AcornHeading><AcornInformationList><dl><div v-for="entry in entries" :key="entry.key"><dt>{{entry.before.detail.name}} · {{entry.targetLabel}}</dt><dd>{{entry.message}} {{entry.readbackError??''}} Return to the original context and open the knowledge base’s Overview to review.</dd></div></dl></AcornInformationList></AcornStack></section></template>
