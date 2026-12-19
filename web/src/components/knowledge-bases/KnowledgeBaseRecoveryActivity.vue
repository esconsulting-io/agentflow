<script setup lang="ts">
import {computed} from 'vue';
import {AcornBox,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import type {KbRecoveryActivity} from '../../lib/kb-recovery-activity';
const props=defineProps<{activity:KbRecoveryActivity;hideContextKey?:string}>();
const entries=computed(()=>props.activity.entries.value.filter(entry=>entry.contextKey!==props.hideContextKey));
</script>
<template><AcornBox v-if="activity.retired.value||entries.length"><AcornStack><AcornText v-if="activity.retired.value" role="alert"><p>The original creation activity session ended. Reopen this workspace.</p></AcornText><AcornText v-for="entry in entries" :key="entry.key" size="sm" :role="entry.phase==='uncertain'?'alert':'status'"><p><strong>{{entry.name}}</strong> · {{entry.targetLabel}} · {{entry.message}}</p></AcornText></AcornStack></AcornBox></template>
