<script setup lang="ts">
import { AcornFileUpload } from '@esconsulting-io/acorn-ui-vue';
import type { FileUploadItem,FileUploadSelectDetail,FileUploadActionDetail } from '@esconsulting-io/acorn-ui-vue';
import { AcornText } from '../AcornTypography';
import { knowledgeBaseFileAccept } from '../../lib/knowledge-base-create';
defineProps<{items:readonly FileUploadItem[];busy:boolean;error:string|null}>();
const emit=defineEmits<{choose:[files:readonly File[]];remove:[id:string]}>();
function choose(event:CustomEvent<FileUploadSelectDetail>){emit('choose',event.detail.files);}
function action(event:CustomEvent<FileUploadActionDetail>){if(event.detail.action==='remove')emit('remove',event.detail.id);}
</script>
<template>
  <section aria-label="Upload files source">
    <AcornFileUpload :items="items" variant="area" presentation="list" label="Choose files"
      description="Drop files here. Accepts PDF, TXT, MD, DOCX, HTML, JSON, CSV and ZIP."
      @file-upload-select-request="choose" @file-upload-action-request="action">
      <input id="kb-source-files" name="files" type="file" aria-label="Source files" data-acorn-file-upload-input multiple
        :accept="knowledgeBaseFileAccept" :disabled="busy" :aria-invalid="error ? 'true' : undefined"
        :aria-describedby="error ? 'kb-source-error' : undefined">
    </AcornFileUpload>
    <AcornText v-if="items.length > 0" size="sm"><p>{{ items.length }} {{ items.length===1?'file':'files' }} selected</p></AcornText>
    <AcornText v-if="error" size="sm" role="alert"><p id="kb-source-error">{{ error }}</p></AcornText>
  </section>
</template>
