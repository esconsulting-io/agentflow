<script setup lang="ts">
import {computed} from 'vue';
import {AcornForm,AcornFormField,AcornInput,AcornSelect,AcornStack} from '@es-agentflow/acorn-ui-vue';
import type {SelectChangeRequestDetail} from '@es-agentflow/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import type {ModelProviderDraft,ProviderDraftField} from '../../lib/model-access-provider-draft.ts';
const props=defineProps<{draft:ModelProviderDraft;disabled?:boolean}>();
const emit=defineEmits<{edit:[field:ProviderDraftField,value:string]}>();
const keyPlaceholder=computed(()=>({bedrock:'Bedrock API key',google:'AIza...',anthropic:'sk-ant-...',xai:'xai-...'}[props.draft.provider]??'sk-...'));
const replacement=computed(()=>props.draft.provider==='bedrock'&&props.draft.saved?.has_custom_key&&(props.draft.authMode!==props.draft.saved.auth_mode||props.draft.region!==(props.draft.saved.aws_region??'')));
const keyRequired=computed(()=>!props.draft.saved?.has_custom_key||Boolean(replacement.value));
function auth(event:CustomEvent<SelectChangeRequestDetail>){if(event.detail.value)emit('edit','authMode',event.detail.value);}
function input(event:Event,field:ProviderDraftField){emit('edit',field,(event.target as HTMLInputElement).value);}
</script>
<template>
 <AcornStack>
  <template v-if="draft.saved?.has_custom_key"><AcornText size="sm"><p>{{draft.saved.key_last_four?`Key ending in ${draft.saved.key_last_four}`:'Credentials saved'}}</p></AcornText><AcornText size="sm"><p>Leave replacement fields blank to keep the saved credentials.</p></AcornText></template>
  <AcornForm layout="horizontal" control-size="md" class="settings-field-layout">
   <form data-acorn-settings-widths aria-label="Provider credentials" @submit.prevent>
    <AcornStack>
     <template v-if="draft.provider==='bedrock'">
      <AcornFormField label="Auth mode"><AcornSelect controlled :value="draft.authMode" @select-change-request="auth"><select data-acorn-select-control :disabled="disabled"><option value="api_key">API key</option><option value="aws_credentials">AWS credentials</option></select></AcornSelect></AcornFormField>
      <AcornInput><AcornFormField label="AWS region (required)"><input :disabled="disabled" aria-required="true" :value="draft.region" placeholder="us-east-1" type="text" autocomplete="off" @input="input($event,'region')"></AcornFormField></AcornInput>
     </template>
     <AcornInput v-if="draft.provider!=='bedrock'||draft.authMode==='api_key'"><AcornFormField :label="keyRequired?'API key (required)':'API key'"><input :disabled="disabled" :aria-required="keyRequired?'true':undefined" :value="draft.apiKey" :placeholder="keyPlaceholder" type="password" autocomplete="new-password" spellcheck="false" @input="input($event,'apiKey')"></AcornFormField></AcornInput>
     <template v-else>
      <AcornInput><AcornFormField :label="keyRequired?'Access key ID (required)':'Access key ID'" help-text="Required for a new AWS credential set."><input :disabled="disabled" :aria-required="keyRequired?'true':undefined" :value="draft.accessKeyId" type="password" autocomplete="new-password" spellcheck="false" @input="input($event,'accessKeyId')"></AcornFormField></AcornInput>
      <AcornInput><AcornFormField :label="keyRequired?'Secret access key (required)':'Secret access key'" help-text="Required for a new AWS credential set."><input :disabled="disabled" :aria-required="keyRequired?'true':undefined" :value="draft.secretAccessKey" type="password" autocomplete="new-password" spellcheck="false" @input="input($event,'secretAccessKey')"></AcornFormField></AcornInput>
      <AcornInput><AcornFormField label="Session token" help-text="Optional."><input :disabled="disabled" :value="draft.sessionToken" type="password" autocomplete="new-password" spellcheck="false" @input="input($event,'sessionToken')"></AcornFormField></AcornInput>
     </template>
    </AcornStack>
   </form>
  </AcornForm>
  <AcornText v-if="replacement" size="sm"><p>Enter replacement credentials for the new region or auth mode.</p></AcornText>
 </AcornStack>
</template>
