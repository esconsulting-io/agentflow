<script setup lang="ts">
import {AcornBox,AcornButton,AcornConfirmationDialog,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import {nextTick,ref} from 'vue';
const props=defineProps<{name:string;targetLabel:string;enabled:boolean;busy:boolean;returnTarget:HTMLElement|null}>();
const emit=defineEmits<{confirm:[];cancel:[]}>();
const open=ref(true);
async function decide(action:'confirm'|'cancel'){if(props.busy)return;if(action==='confirm')emit('confirm');else{open.value=false;await nextTick();emit('cancel');}}
</script>
<template>
 <Teleport to="body"><AcornConfirmationDialog :open="open" :final-focus-element="returnTarget" @confirmation-action="decide($event.detail.action)"><section data-acorn-confirmation-dialog-content>
  <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Make {{name}} {{enabled?'available':'unavailable'}} for {{targetLabel}}</h2></AcornHeading></header>
  <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>{{enabled?'Allow new assignments in this target.':'Prevent new assignments in this target.'}} Existing agent assignments remain in place. Affects downstream scopes that inherit this setting.</p></AcornText></AcornBox></div>
  <footer><AcornStack direction="inline"><AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel :disabled="busy">Cancel</button></AcornButton><AcornButton variant="primary" :loading="busy"><button type="button" data-acorn-confirmation-dialog-confirm :disabled="busy">{{enabled?'Make available':'Make unavailable'}}</button></AcornButton></AcornStack></footer>
 </section></AcornConfirmationDialog></Teleport>
</template>
