<script setup lang="ts">
import {computed} from 'vue';
import {AcornBox,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import type {KbReplacementActivity} from '../../lib/kb-replacement-activity';
const props=defineProps<{activity:KbReplacementActivity;hideContextKey?:string;hideId?:string}>();
const entries=computed(()=>props.activity.entries.value.filter(entry=>entry.contextKey!==props.hideContextKey||entry.kbId!==props.hideId));
</script>
<template><AcornBox v-if="entries.length"><AcornStack><AcornText v-for="entry in entries" :key="entry.key" :role="['uncertain','rejected','forbidden','conflict'].includes(entry.phase)?'alert':'status'"><p><strong>{{entry.kbName}}</strong> · {{entry.targetLabel}} · {{entry.fileName}} · {{entry.message}} Return to the original context and Files tab to check or review.</p></AcornText></AcornStack></AcornBox></template>
