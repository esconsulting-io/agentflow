<script setup lang="ts">
import { useId } from 'vue';
import { AcornFileUpload } from '@esconsulting-io/acorn-ui-vue';
import CreateDialog from './CreateDialog.vue';

const props = defineProps<{
  open: boolean;
  title: string;
  description: string;
  accept?: string;
  returnFocus: HTMLElement | null;
}>();
const emit = defineEmits<{ close: []; select: [files: readonly File[]] }>();
const inputId = useId();

function select(files: readonly File[]) {
  if (props.open && files.length) emit('select', files);
}
</script>

<template>
  <Teleport to="body">
    <CreateDialog :open="open" :title="title" close-aria-label="Close upload dialog" :initial-focus="null"
      :return-focus="returnFocus" @close="emit('close')">
      <AcornFileUpload variant="area" label="Choose files" :description="description" @file-upload-select-request="select($event.detail.files)">
        <input :id="inputId" type="file" data-acorn-file-upload-input aria-label="Choose files" multiple :accept="accept" :disabled="!open">
      </AcornFileUpload>
    </CreateDialog>
  </Teleport>
</template>
