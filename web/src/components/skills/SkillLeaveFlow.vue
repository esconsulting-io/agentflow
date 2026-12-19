<script setup lang="ts">
import{nextTick,ref}from'vue';
import{AcornBox,AcornButton,AcornConfirmationDialog,AcornStack}from'@esconsulting-io/acorn-ui-vue';
import{AcornHeading,AcornText}from'../AcornTypography';
defineProps<{name:string;returnTarget:HTMLElement|null}>();const emit=defineEmits<{decide:[discard:boolean]}>();const open=ref(true);
async function decide(discard:boolean){open.value=false;await nextTick();emit('decide',discard);}
</script>
<template><Teleport to="body"><AcornConfirmationDialog :open="open" :final-focus-element="returnTarget" @confirmation-action="decide($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content data-skills-leave-dialog>
 <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Unsaved skill changes</h2></AcornHeading></header>
 <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>Discard unsaved changes to {{name}} before leaving?</p></AcornText></AcornBox></div>
 <footer><AcornStack direction="inline"><AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel>Keep editing</button></AcornButton><AcornButton variant="destructive"><button type="button" data-acorn-confirmation-dialog-confirm>Discard changes</button></AcornButton></AcornStack></footer>
</section></AcornConfirmationDialog></Teleport></template>
