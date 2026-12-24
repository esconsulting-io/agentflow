<script setup lang="ts">
import {ref} from 'vue';
import {AcornSelect,AcornForm,AcornFormField,AcornInput,AcornInformationList,AcornStack} from '@es-agentflow/acorn-ui-vue';
import type {SelectChangeRequestDetail,SelectElement} from '@es-agentflow/acorn-ui-vue';
import type {IntegrationDraft,IntegrationField,IntegrationFieldErrors} from '../../lib/integration-settings';
import {integrationAuthLabel} from '../../lib/integration-settings';
const props=defineProps<{draft:IntegrationDraft;editing:boolean;configured:boolean;busy:boolean;errors:IntegrationFieldErrors;formId:string}>();
const emit=defineEmits<{change:[field:IntegrationField|'auth',value:string];submit:[]}>();
const name=ref<HTMLInputElement|null>(null),slug=ref<HTMLInputElement|null>(null),url=ref<HTMLInputElement|null>(null),header=ref<HTMLInputElement|null>(null),key=ref<HTMLInputElement|null>(null);
const authOptions=[{value:'api_key',label:'API key in header'},{value:'bearer',label:'Bearer token'},{value:'api_key_query',label:'API key in query parameter'},{value:'none',label:'No authentication'}];
function authChange(event:CustomEvent<SelectChangeRequestDetail>){if(!event.detail.value||props.busy)return;emit('change','auth',event.detail.value);(event.currentTarget as SelectElement).value=event.detail.value;}
defineExpose({focusField:(field:IntegrationField)=>({name,slug,url,header,key}[field].value?.focus({preventScroll:false}))});
</script>
<template>
 <AcornForm layout="vertical" :control-size="editing ? 'sm' : 'md'"><form :id="formId" novalidate @submit.prevent="emit('submit')"><fieldset class="integration-fields" :disabled="busy"><legend class="sr-only">Custom API integration</legend><AcornStack>
  <AcornInput><AcornFormField label="Name (required)" :error-message="errors.name??''"><input ref="name" name="name" required :aria-invalid="Boolean(errors.name)" type="text" :value="draft.name" aria-required="true" @input="emit('change','name',($event.target as HTMLInputElement).value)"/></AcornFormField></AcornInput>
  <AcornInput><AcornFormField :label="editing?'Identifier':'Identifier (required)'" :error-message="errors.slug??''" :help-text="editing?'Stable reference used by your tools.':'A unique identifier that you can change before saving.'"><input ref="slug" name="slug" :required="!editing" :aria-invalid="Boolean(errors.slug)" type="text" :value="draft.slug" :disabled="editing||busy" :aria-required="!editing" @input="emit('change','slug',($event.target as HTMLInputElement).value)"/></AcornFormField></AcornInput>
  <AcornInput><AcornFormField label="API URL (required)" :error-message="errors.url??''"><input ref="url" name="url" required :aria-invalid="Boolean(errors.url)" type="text" inputmode="url" :value="draft.url" placeholder="https://api.example.com/v1" aria-required="true" @input="emit('change','url',($event.target as HTMLInputElement).value)"/></AcornFormField></AcornInput>
  <AcornInformationList v-if="editing"><dl><div><dt>Auth</dt><dd>{{integrationAuthLabel(draft.auth)}}</dd></div></dl></AcornInformationList>
  <AcornFormField v-else label="Auth"><AcornSelect :value="draft.auth" controlled @select-change-request="authChange"><select :id="formId+'-auth'" name="auth" data-acorn-select-control :disabled="busy"><option v-for="option in authOptions" :key="option.value" :value="option.value" :selected="option.value==='api_key'">{{option.label}}</option></select></AcornSelect></AcornFormField>
  <AcornInput v-if="draft.auth==='api_key'||draft.auth==='api_key_query'"><AcornFormField :label="draft.auth==='api_key_query'?'Query parameter name (required)':'Header name (required)'" :error-message="errors.header??''" :help-text="editing&&draft.auth==='api_key_query'?'The saved query parameter cannot change.':''"><input ref="header" name="header" required :aria-invalid="Boolean(errors.header)" type="text" :value="draft.header" :disabled="busy||editing&&draft.auth==='api_key_query'" aria-required="true" @input="emit('change','header',($event.target as HTMLInputElement).value)"/></AcornFormField></AcornInput>
  <AcornInput v-if="draft.auth!=='none'"><AcornFormField :label="(draft.auth==='bearer'?'Token':'API key')+(configured?'':' (required)')" :error-message="errors.key??''" :help-text="configured?'Leave blank to keep the saved credential, or enter a replacement.':draft.auth==='bearer'?'Enter only the token. Bearer is added automatically.':'Enter the key required by this API.'"><input ref="key" name="key" :required="!configured" :aria-invalid="Boolean(errors.key)" type="password" autocomplete="new-password" :value="draft.key" :aria-required="!configured" @input="emit('change','key',($event.target as HTMLInputElement).value)"/></AcornFormField></AcornInput>
 </AcornStack></fieldset></form></AcornForm>
</template>
