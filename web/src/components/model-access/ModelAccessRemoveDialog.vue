<script setup lang="ts">
import {ref} from 'vue';
import {AcornBox,AcornButton,AcornDialog,AcornStack,AcornSurfaceHeader} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import type {ModelRemoveView} from '../../lib/model-access-provider-remove.ts';
defineProps<{remove:ModelRemoveView;returnTo:HTMLElement|null}>();
defineEmits<{cancel:[];confirm:[]}>();
const cancelButton=ref<HTMLButtonElement|null>(null);
</script>
<template>
 <AcornDialog :open="Boolean(remove.confirmation)" controlled :initial-focus-element="cancelButton" :final-focus-element="returnTo" @dialog-open-change="!$event.detail.open&&!remove.busy&&$emit('cancel')">
  <section data-acorn-dialog-content class="model-remove-dialog"><header><AcornSurfaceHeader><AcornHeading slot="heading" size="sm"><h2 data-acorn-dialog-title>Remove {{remove.confirmation?.name??''}} provider?</h2></AcornHeading></AcornSurfaceHeader></header>
   <div data-acorn-dialog-body><AcornBox><AcornStack><AcornText size="sm"><p>Remove the saved {{remove.confirmation?.name}} configuration and its allowed models?</p></AcornText><AcornText v-if="remove.busy" size="sm" role="status"><p>Removing provider…</p></AcornText></AcornStack></AcornBox></div>
   <footer class="model-remove-actions"><AcornButton variant="secondary" size="sm"><button ref="cancelButton" type="button" data-acorn-dialog-close :disabled="remove.busy" @click="$emit('cancel')">Cancel</button></AcornButton><AcornButton variant="destructive" size="sm" :loading="remove.busy"><button type="button" :disabled="remove.busy" @click="$emit('confirm')">Remove provider</button></AcornButton></footer>
  </section>
 </AcornDialog>
</template>
<style scoped>.model-remove-dialog{inline-size:min(30rem,calc(100vw - 2rem));}.model-remove-actions{display:flex;flex-wrap:wrap;justify-content:flex-end;gap:var(--acorn-space-sm);padding:var(--acorn-space-md);}</style>
