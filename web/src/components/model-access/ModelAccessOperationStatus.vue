<script setup lang="ts">
import {AcornButton,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import type {ModelAccessOperation} from '../../lib/model-access-requests.ts';
defineProps<{operation:ModelAccessOperation;checking:boolean}>();
defineEmits<{reconcile:[];review:[]}>();
</script>
<template><AcornStack><AcornText size="sm" role="status"><p>{{operation.phase==='unconfirmed'?`${operation.label} outcome unconfirmed.`:`${operation.label} pending…`}}</p></AcornText><AcornText v-if="operation.status" size="sm" role="status"><p>{{operation.status}}</p></AcornText><AcornButton v-if="operation.phase==='unconfirmed'" variant="secondary" size="sm"><button type="button" :disabled="checking" @click="$emit('reconcile')">Check saved operation</button></AcornButton><AcornButton v-if="operation.reviewReady" variant="secondary" size="sm"><button type="button" :disabled="checking" @click="$emit('review')">Review saved operation</button></AcornButton></AcornStack></template>
