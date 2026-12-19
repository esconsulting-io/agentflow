<script setup lang="ts">
import { computed } from 'vue';
import {AcornConfirmationDialog,AcornBox,AcornButton,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
const props=defineProps<{open:boolean;returnTarget:HTMLElement|null;editingDetails?:boolean;artifactName?:string}>();
const emit=defineEmits<{keep:[];discard:[]}>();
const message = computed(() => {
  if (props.artifactName) return `Unsaved changes to ${props.artifactName} will be lost.`;
  return props.editingDetails ? 'Discard the artifact details before leaving?' : 'Discard the artifact name and description before leaving?';
});
</script>
<template><Teleport to="body"><AcornConfirmationDialog :open="open" :final-focus-element="returnTarget" @confirmation-action="$event.detail.action==='confirm'?emit('discard'):emit('keep')"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Unsaved artifact changes</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>{{ message }}</p></AcornText></AcornBox></div><footer><AcornStack direction="inline"><AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel>Keep editing</button></AcornButton><AcornButton variant="destructive"><button type="button" data-acorn-confirmation-dialog-confirm>Discard changes</button></AcornButton></AcornStack></footer></section></AcornConfirmationDialog></Teleport></template>
