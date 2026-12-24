<script setup lang="ts">
import {AcornBox,AcornButton,AcornConfirmationDialog,AcornStack} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import type {ModelRemoveView} from '../../lib/model-access-provider-remove.ts';
const props=defineProps<{remove:ModelRemoveView;returnTo:HTMLElement|null}>();
const emit=defineEmits<{cancel:[];confirm:[]}>();
function decide(action:'confirm'|'cancel'){if(props.remove.busy)return;if(action==='confirm')emit('confirm');else emit('cancel');}
</script>
<template>
 <AcornConfirmationDialog :open="Boolean(remove.confirmation)" :final-focus-element="returnTo" hide-header-close @confirmation-action="decide($event.detail.action)">
  <section data-acorn-confirmation-dialog-content class="model-remove-dialog"><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Remove {{remove.confirmation?.name??''}} provider?</h2></AcornHeading></header>
   <div data-acorn-confirmation-dialog-body><AcornBox><AcornStack><AcornText size="sm"><p data-acorn-confirmation-dialog-message>Remove the saved {{remove.confirmation?.name}} configuration and its allowed models?</p></AcornText><AcornText v-if="remove.busy" size="sm" role="status"><p>Removing provider…</p></AcornText></AcornStack></AcornBox></div>
   <footer class="model-remove-actions"><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel :disabled="remove.busy">Cancel</button></AcornButton><AcornButton variant="destructive" size="sm" :loading="remove.busy"><button type="button" data-acorn-confirmation-dialog-confirm :disabled="remove.busy">Remove provider</button></AcornButton></footer>
  </section>
 </AcornConfirmationDialog>
</template>
<style scoped>.model-remove-dialog{inline-size:min(30rem,calc(100vw - 2rem));}.model-remove-actions{display:flex;flex-wrap:wrap;justify-content:flex-end;gap:var(--acorn-space-sm);padding:var(--acorn-space-md);}</style>
