<script setup lang="ts">
import {AcornButton,AcornCodeViewer,AcornInformationList,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading} from '../AcornTypography';
import type { ToolkitExport } from "../../lib/responses/toolkits.ts";
import type {ToolModuleDraft} from '../../lib/tool-module-import';
const props=defineProps<{module:ToolkitExport;canManage:boolean;busy:boolean}>();
const emit=defineEmits<{edit:[source:HTMLButtonElement,draft:ToolModuleDraft]}>();
function edit(event:Event){if(!props.canManage||props.busy)return;emit('edit',event.currentTarget as HTMLButtonElement,{filename:props.module.module_name+'.ts',module_name:props.module.module_name,source:props.module.source});}
</script>
<template>
 <section aria-labelledby="tool-module-source-heading"><AcornStack>
  <AcornHeading size="sm"><h3 id="tool-module-source-heading">Module source</h3></AcornHeading>
  <AcornInformationList><dl><div><dt>Module</dt><dd>{{module.module_name}}</dd></div></dl></AcornInformationList>
  <AcornCodeViewer :content="module.source" language="typescript" label="Archived module source" :wrap="true" :line-numbers="false" :show-copy="false"/>
  <div class="tool-settings-actions"><AcornButton variant="secondary" size="sm"><a :href="'data:text/typescript;charset=utf-8,'+encodeURIComponent(module.source)" :download="module.module_name+'.ts'">Download module</a></AcornButton><AcornButton v-if="canManage" variant="secondary" size="sm"><button type="button" :disabled="busy" @click="edit">Edit module</button></AcornButton></div>
 </AcornStack></section>
</template>
