<script setup lang="ts">
import{nextTick,ref}from'vue';
import{AcornButton,AcornStack}from'@esconsulting-io/acorn-ui-vue';
import{AcornHeading,AcornText}from'../AcornTypography';
import{addSkillsAuthoringFile,renameSkillsAuthoringFile}from'../../lib/skills-authoring-files';
import SkillAuthoringFile from'./SkillAuthoringFile.vue';
const props=defineProps<{files:Record<string,string>;readOnly:boolean}>();
const emit=defineEmits<{change:[files:Record<string,string>]}>();
const addControl=ref<HTMLButtonElement|null>(null),editors=new Map<string,InstanceType<typeof SkillAuthoringFile>>();
function editorRef(path:string,value:unknown){if(value)editors.set(path,value as InstanceType<typeof SkillAuthoringFile>);else editors.delete(path);}
async function add(){if(props.readOnly)return;const result=addSkillsAuthoringFile(props.files);emit('change',result.files);await nextTick();editors.get(result.path)?.focusPath();}
async function rename(path:string,nextPath:string){if(props.readOnly)return;const next=renameSkillsAuthoringFile(props.files,path,nextPath);if(next===props.files)return;emit('change',next);await nextTick();if(document.activeElement===document.body)editors.get(nextPath)?.focusContent();}
function content(path:string,value:string){if(!props.readOnly&&Object.hasOwn(props.files,path))emit('change',{...props.files,[path]:value});}
async function remove(path:string){if(props.readOnly)return;const keys=Object.keys(props.files),index=keys.indexOf(path),remaining=keys.filter(key=>key!==path);emit('change',Object.fromEntries(Object.entries(props.files).filter(([key])=>key!==path)));await nextTick();const next=remaining[index]??remaining.at(-1);if(next)editors.get(next)?.focusPath();else addControl.value?.focus({preventScroll:true});}
</script>
<template><section aria-label="Support files"><AcornStack>
 <AcornHeading size="sm"><h3>Support files</h3></AcornHeading>
 <AcornButton v-if="!readOnly" variant="secondary" size="sm"><button ref="addControl" type="button" @click="add">Add support file</button></AcornButton>
 <AcornText v-if="!Object.keys(files).length" size="sm"><p>No support files added.</p></AcornText>
 <SkillAuthoringFile v-for="(value,path) in files" :key="path" :ref="value=>editorRef(String(path),value)" :path="String(path)" :content="value" :read-only="readOnly" @rename="rename" @content="content" @remove="remove" />
</AcornStack></section></template>
