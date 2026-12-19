<script setup lang="ts">
import {AcornConfirmationDialog,AcornBox,AcornButton,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import type {ArtifactAvailabilityConfirmation} from '../../lib/artifacts';
const props=defineProps<{confirmation:ArtifactAvailabilityConfirmation;busy:boolean;returnTarget:HTMLElement|null}>();
const emit=defineEmits<{confirm:[];cancel:[]}>();
function decide(action:'confirm'|'cancel'){if(props.busy)return;if(action==='confirm')emit('confirm');else emit('cancel');}
</script>
<template>
 <Teleport to="body"><AcornConfirmationDialog :open="true" :final-focus-element="returnTarget" @confirmation-action="decide($event.detail.action)"><section data-acorn-confirmation-dialog-content>
  <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Make {{confirmation.label}} {{confirmation.command.available?'available':'unavailable'}} for {{confirmation.targetLabel}}</h2></AcornHeading></header>
  <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>{{confirmation.command.available?'Agents can use this artifact wherever it is available in this scope.':'Agents cannot use this artifact in this scope.'}} Existing agent assignments remain in place. {{confirmation.command.mode==='tenant'?'Affects downstream scopes that inherit this setting.':'Affects this scope and downstream scopes that inherit this setting.'}}</p></AcornText></AcornBox></div>
  <footer><AcornStack direction="inline"><AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel :disabled="busy">Cancel</button></AcornButton><AcornButton variant="primary" :loading="busy"><button type="button" data-acorn-confirmation-dialog-confirm :disabled="busy">{{confirmation.command.available?'Make available':'Make unavailable'}}</button></AcornButton></AcornStack></footer>
 </section></AcornConfirmationDialog></Teleport>
</template>
