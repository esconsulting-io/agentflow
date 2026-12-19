<script setup lang="ts">
import {computed} from 'vue';
import {AcornBox,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import type {KbAvailabilityActivity} from '../../lib/kb-availability-activity';
const props=defineProps<{activity:KbAvailabilityActivity;hideContextKey?:string;hideId?:string}>();
const entries=computed(()=>props.activity.entries.value.filter(entry=>entry.contextKey!==props.hideContextKey||entry.id!==props.hideId));
</script>
<template><AcornBox v-if="activity.retired.value||entries.length"><AcornStack><AcornText v-if="activity.retired.value" role="alert"><p>The original knowledge base availability session ended. Reopen this workspace. A change already sent may still finish.</p></AcornText><AcornText v-for="entry in entries" :key="entry.key" :role="['uncertain','conflict','forbidden','rejected'].includes(entry.phase)?'alert':'status'"><p><strong>{{entry.name}}</strong> · {{entry.targetLabel}} · {{entry.message}}</p></AcornText></AcornStack></AcornBox></template>
