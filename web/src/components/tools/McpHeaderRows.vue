<script setup lang="ts">
import {computed,nextTick,watch} from 'vue';
import type {ComponentPublicInstance} from 'vue';
import {AcornButton,AcornFormField,AcornInput,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {mcpCredentialPayload} from '../../lib/mcp-settings';
import type {McpHeaderRow} from '../../lib/mcp-settings';
const props=defineProps<{rows:readonly McpHeaderRow[];disabled:boolean;showErrors?:boolean}>();
const emit=defineEmits<{change:[index:number,field:'name'|'value',value:string];add:[];remove:[index:number]}>();
const controls=new Map<string,HTMLInputElement>();
function remember(key:string,element:Element|ComponentPublicInstance|null){if(element instanceof HTMLInputElement)controls.set(key,element);else controls.delete(key);}
const errors=computed(()=>props.rows.map(row=>{
 if(!props.showErrors)return {name:'',value:''};
 try{mcpCredentialPayload([row]);if(props.rows.filter(candidate=>candidate.name.toLowerCase()===row.name.toLowerCase()).length>1)return {name:'HTTP header names must be unique.',value:''};}
 catch(reason){const message=reason instanceof Error?reason.message:'Check this header.';return /values/.test(message)?{name:'',value:message}:{name:message,value:''};}
 return {name:'',value:''};
}));
watch(()=>props.showErrors,async show=>{if(!show)return;await nextTick();const index=errors.value.findIndex(error=>error.name||error.value),row=props.rows[index];if(row)controls.get(row.id+(errors.value[index]!.name?'-name':'-value'))?.focus();});
async function remove(index:number){emit('remove',index);await nextTick();const row=props.rows[Math.min(index,props.rows.length-1)];if(row)controls.get(row.id+'-name')?.focus();}
</script>
<template><AcornStack>
 <div v-for="(row,index) in rows" :key="row.id" class="mcp-header-row">
  <AcornInput><AcornFormField :label="'Header '+(index+1)" :error-message="errors[index]?.name"><input :ref="element=>remember(row.id+'-name',element)" :value="row.name" type="text" autocomplete="off" :aria-invalid="errors[index]?.name?'true':undefined" :disabled="disabled" @input="emit('change',index,'name',($event.target as HTMLInputElement).value)"/></AcornFormField></AcornInput>
  <AcornInput><AcornFormField :label="'Value '+(index+1)" :error-message="errors[index]?.value"><input :ref="element=>remember(row.id+'-value',element)" :value="row.value" type="password" autocomplete="new-password" :aria-invalid="errors[index]?.value?'true':undefined" :disabled="disabled" @input="emit('change',index,'value',($event.target as HTMLInputElement).value)"/></AcornFormField></AcornInput>
  <AcornButton variant="ghost" size="sm"><button type="button" :aria-label="'Remove header '+(index+1)" :disabled="disabled" @click="remove(index)">Remove header</button></AcornButton>
 </div>
 <AcornButton variant="secondary" size="sm"><button type="button" :disabled="disabled" @click="emit('add')">Add header</button></AcornButton>
</AcornStack></template>
