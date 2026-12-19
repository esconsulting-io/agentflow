<script setup lang="ts">
import {ref,watch} from 'vue';
import {AcornBadge,AcornButton,AcornContentSection,AcornDisclosure,AcornInformationList,AcornLoadingIndicator,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import type {McpDiscoveryView} from '../../composables/useMcpDiscovery';
const props=defineProps<{view:McpDiscoveryView;canTest:boolean;reportedImports:number; part: "saved" | "test"; testing?: boolean}>();
const emit=defineEmits<{test:[source:HTMLElement];retry:[];reconcile:[]}>();
const recoveryButton=ref<HTMLButtonElement|null>(null),heading=ref<HTMLElement|null>(null);
let restoreRecoveryFocus=false;
function reconcile(event:MouseEvent){restoreRecoveryFocus=document.activeElement===event.currentTarget;emit('reconcile');}
watch(()=>props.view.busy,(busy,previous)=>{
 if(previous!=='refresh'||busy||!restoreRecoveryFocus)return;
 restoreRecoveryFocus=false;
 if(document.activeElement===document.body)(recoveryButton.value??heading.value)?.focus({preventScroll:true});
},{flush:'post'});
</script>
<template>
 <AcornContentSection role="region" :aria-label="part === 'test' ? 'Connection test results' : 'Saved MCP tools'"><AcornHeading slot="heading" size="sm"><h3 ref="heading" tabindex="-1">{{ part === 'test' ? 'Discovered tools' : 'Saved MCP tools' }}</h3></AcornHeading><AcornStack>
  <template v-if="part === 'saved'">
  <AcornText size="sm"><p>Test uses the saved server settings and credentials.</p></AcornText>
  <AcornButton variant="secondary" size="sm" :loading="view.busy==='test'"><button type="button" :disabled="!canTest" @click="$emit('test', $event.currentTarget as HTMLElement)">Test connection</button></AcornButton>
  </template>
  <template v-if="!testing || part === 'test'">
  <template v-if="view.busy==='test'"><AcornLoadingIndicator aria-hidden="true"/><AcornText size="sm" role="status"><p>Testing connection…</p></AcornText></template>
  <template v-if="view.loadState==='loading'"><AcornLoadingIndicator aria-hidden="true"/><AcornText size="sm" role="status"><p>Loading saved MCP catalog…</p></AcornText></template>
  <template v-else-if="view.loadState==='error'"><AcornText size="sm" role="alert"><p>{{view.loadError}}</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" :disabled="Boolean(view.busy)" @click="$emit('retry')">Retry saved tools</button></AcornButton></template>
  <AcornText v-if="view.error" size="sm" role="alert"><p>{{view.error}}</p></AcornText>
  <AcornText v-if="view.message" size="sm" :role="view.countsUnconfirmed?'alert':'status'"><p>{{view.message}}</p></AcornText>
  <AcornButton v-if="view.unknown||view.countsUnconfirmed" variant="secondary" size="sm" :loading="view.busy==='refresh'"><button ref="recoveryButton" type="button" :disabled="Boolean(view.busy)" @click="reconcile">Check saved state</button></AcornButton>
  <template v-if="view.loadState==='ready'">
   <AcornText v-if="!view.catalog&&!view.error" size="sm"><p>No saved catalog. This server reports {{reportedImports}} imported tool links. Test the saved connection to inspect current tools.</p></AcornText>
   <AcornText v-else-if="view.catalog&&!view.catalog.tools.length" size="sm"><p>No tools were returned in this catalog.</p></AcornText>
   <AcornInformationList v-if="view.catalog"><dl><div><dt>Discovered tools</dt><dd>{{view.catalog.tools.length}}</dd></div><div><dt>Imported links</dt><dd>{{view.catalog.tools.filter(tool=>tool.imported_tool_id).length}}</dd></div></dl></AcornInformationList>
   <article v-for="tool in view.catalog?.tools??[]" :key="tool.remote_tool_name" :aria-label="tool.remote_tool_name"><AcornStack>
    <AcornText size="sm"><p><strong>{{tool.remote_tool_name}}</strong></p></AcornText><AcornText v-if="tool.description" size="sm"><p>{{tool.description}}</p></AcornText>
    <div><AcornBadge size="sm" :tone="tool.imported_tool_id?'success':'neutral'">{{tool.imported_tool_id?'Imported':'Not imported'}}</AcornBadge></div>
    <AcornDisclosure label="Input schema"><pre class="mcp-tool-schema"><code>{{JSON.stringify(tool.input_schema,null,2)}}</code></pre></AcornDisclosure>
    <AcornDisclosure v-if="tool.output_schema" label="Output schema"><pre class="mcp-tool-schema"><code>{{JSON.stringify(tool.output_schema,null,2)}}</code></pre></AcornDisclosure>
   </AcornStack></article>
  </template>
  </template>
 </AcornStack></AcornContentSection>
</template>
