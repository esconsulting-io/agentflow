<script setup lang="ts">
import{nextTick,ref}from'vue';
import{AcornBox,AcornButton,AcornConfirmationDialog,AcornStack}from'@esconsulting-io/acorn-ui-vue';
import{AcornHeading,AcornText}from'../AcornTypography';
const props=defineProps<{name:string;busy:boolean;returnTarget:HTMLElement|null}>();
const emit=defineEmits<{confirm:[];cancel:[]}>();const open=ref(true);
async function decide(action:'confirm'|'cancel'){if(props.busy)return;if(action==='confirm')emit('confirm');else{open.value=false;await nextTick();emit('cancel');}}
</script>
<template><Teleport to="body"><AcornConfirmationDialog :open="open" :final-focus-element="returnTarget" @confirmation-action="decide($event.detail.action)"><section data-acorn-confirmation-dialog-content>
 <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Delete skill?</h2></AcornHeading></header>
 <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>Delete {{name}} and its saved support files? This action cannot be undone.</p></AcornText></AcornBox></div>
 <footer><AcornStack direction="inline"><AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel :disabled="busy">Cancel</button></AcornButton><AcornButton variant="destructive" :loading="busy"><button type="button" data-acorn-confirmation-dialog-confirm :disabled="busy">Delete</button></AcornButton></AcornStack></footer>
</section></AcornConfirmationDialog></Teleport></template>
