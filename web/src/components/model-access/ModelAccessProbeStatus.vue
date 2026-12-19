<script setup lang="ts">
import {computed} from 'vue';
import {withModelLabels} from '../../lib/model-display';
import {AcornButton,AcornModelChip,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import type {ModelProbeView} from '../../lib/model-access-probes.ts';
import type {ModelAccessModel} from '../../lib/model-access.ts';
const props=defineProps<{probe:ModelProbeView;provider:string;models:readonly ModelAccessModel[];part:'actions'|'result'}>();
defineEmits<{test:[source:HTMLElement];refresh:[source:HTMLElement]}>();
const tested=computed(()=>withModelLabels(props.probe.tested.map(model=>({
 model,provider:props.provider,label:props.models.find(entry=>entry.id===model)?.name,
}))));
</script>
<template>
 <AcornStack v-if="part==='actions'"><AcornText v-if="probe.testUnavailable" size="sm"><p>Key testing is unavailable in this workspace.</p></AcornText><AcornText v-if="provider==='bedrock'&&probe.discoveryUnavailable" size="sm"><p>Model discovery is unavailable in this workspace.</p></AcornText>
  <div class="model-probe-actions"><AcornButton variant="secondary" size="sm" :loading="probe.kind==='test'"><button type="button" :disabled="!probe.canTest" @click="$emit('test', $event.currentTarget as HTMLElement)">Test Key</button></AcornButton><AcornButton v-if="provider==='bedrock'" variant="secondary" size="sm" :loading="probe.kind==='refresh'"><button type="button" :disabled="!probe.canRefresh" @click="$emit('refresh', $event.currentTarget as HTMLElement)">Discover models</button></AcornButton></div>
  <AcornText v-if="probe.sampleLimited" size="sm"><p>Tests up to 3 models.</p></AcornText>
 </AcornStack>
 <AcornStack v-else>
  <AcornText v-if="probe.busy" size="sm" role="status"><p>{{probe.kind==='test'?'Testing replacement credentials…':'Discovering Bedrock models…'}}</p></AcornText>
  <AcornText v-if="probe.error" size="sm" role="alert"><p>{{probe.error}}</p></AcornText>
  <AcornText v-if="probe.status" size="sm" role="status"><p>{{probe.status}}</p></AcornText>
  <section v-if="probe.status==='API key test succeeded.'" aria-label="Tested models">
    <AcornStack>
      <AcornText v-if="probe.tested.length" size="sm"><p>Tested models</p></AcornText>
      <ul v-if="probe.tested.length" class="tested-models" role="list">
        <li v-for="{model,label} in tested" :key="model"><AcornModelChip :model="model" :label="label" :provider="provider" overflow="wrap" /></li>
      </ul>
      <AcornText v-else size="sm"><p>No matching model IDs were reported.</p></AcornText>
      <AcornText size="sm"><p>These results apply to this draft and the reported models. Credentials and model choices have not been saved.</p></AcornText>
    </AcornStack>
  </section>
 </AcornStack>
</template>
<style scoped>
.model-probe-actions,.tested-models{display:flex;flex-wrap:wrap;gap:var(--acorn-space-sm);}
.tested-models{margin:0;padding:0;list-style:none;}
.tested-models li{min-inline-size:0;max-inline-size:100%;}
</style>
