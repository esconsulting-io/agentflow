<script setup lang="ts">
import{nextTick,ref,watch}from'vue';
import{AcornButton,AcornFormField,AcornInput,AcornStack,AcornTextArea}from'@esconsulting-io/acorn-ui-vue';
const props=defineProps<{path:string;content:string;readOnly:boolean}>();
const emit=defineEmits<{rename:[path:string,nextPath:string];content:[path:string,value:string];remove:[path:string]}>();
const pathDraft=ref(props.path),pathControl=ref<HTMLInputElement|null>(null),contentControl=ref<HTMLTextAreaElement|null>(null);
watch(()=>props.path,value=>{pathDraft.value=value;});
async function rename(){if(props.readOnly)return;emit('rename',props.path,pathDraft.value);await nextTick();pathDraft.value=props.path;}
defineExpose({focusPath:()=>pathControl.value?.focus({preventScroll:true}),focusContent:()=>contentControl.value?.focus({preventScroll:true})});
</script>
<template><AcornStack>
 <AcornInput><AcornFormField label="Support file path"><input ref="pathControl" v-model="pathDraft" dir="ltr" :disabled="readOnly" @change="rename" /></AcornFormField></AcornInput>
 <AcornTextArea><AcornFormField label="Support file content"><textarea ref="contentControl" dir="ltr" rows="6" :value="content" :disabled="readOnly" @input="emit('content',path,($event.target as HTMLTextAreaElement).value)" /></AcornFormField></AcornTextArea>
 <AcornButton v-if="!readOnly" variant="destructive" size="sm"><button type="button" :aria-label="`Remove support file ${path}`" @click="emit('remove',path)">Remove file</button></AcornButton>
</AcornStack></template>
