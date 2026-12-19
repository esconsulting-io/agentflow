<script setup lang="ts">
import {ref} from 'vue';
import {AcornButton,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import type {ModelProviderSaveView} from '../../lib/model-access-provider-save.ts';
defineProps<{save:ModelProviderSaveView}>();
defineEmits<{reconcile:[];review:[]}>();
const error=ref<HTMLElement|null>(null),check=ref<HTMLButtonElement|null>(null);
defineExpose({focusFeedback:()=>(check.value??error.value)?.focus()});
</script>
<template>
 <AcornStack v-if="save.issues.length || save.error || save.status || save.uncertain || save.reviewReady">
  <AcornText v-if="save.issues.length && !save.uncertain" size="sm"><p>{{save.issues.join(' ')}}</p></AcornText>
  <AcornText v-if="save.error" size="sm" role="alert"><p ref="error" tabindex="-1">{{save.error}}</p></AcornText>
  <AcornText v-if="save.status" size="sm" role="status"><p>{{save.status}}</p></AcornText>
  <div class="model-save-actions"><AcornButton v-if="save.uncertain" variant="secondary" size="sm"><button ref="check" type="button" :disabled="save.busy" @click="$emit('reconcile')">Check saved provider</button></AcornButton><AcornButton v-if="save.reviewReady" variant="secondary" size="sm"><button type="button" :disabled="save.busy" @click="$emit('review')">Review saved provider</button></AcornButton></div>
 </AcornStack>
</template>
<style scoped>.model-save-actions{display:flex;flex-wrap:wrap;justify-content:flex-end;gap:var(--acorn-space-sm);}</style>
