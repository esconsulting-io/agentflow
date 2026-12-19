<script setup lang="ts">
import { ref } from 'vue';
import type { WorkspaceSession } from '../../lib/core-session';
import { AcornBox, AcornButton, AcornInlineAlert, AcornStack, AcornText } from '@esconsulting-io/acorn-ui-vue';
import { checkHostedArtifactPrompt, installProjectBrief, projectBriefPrompt } from './definition';

const props = defineProps<{ client: WorkspaceSession; tenant: string }>();
const busy = ref(false), installed = ref(false), error = ref('');
const promptStatus = ref('');
async function checkPrompt() {
  if (busy.value) return;
  busy.value = true; error.value = ''; promptStatus.value = '';
  try { promptStatus.value = await checkHostedArtifactPrompt(props.client, props.tenant); }
  catch (cause) { error.value = cause instanceof Error ? cause.message : 'The hosted prompt preview failed.'; }
  finally { busy.value = false; }
}
async function install() {
  if (busy.value) return;
  busy.value = true; error.value = '';
  try { await installProjectBrief(props.client, props.tenant); installed.value = true; }
  catch (cause) { error.value = cause instanceof Error ? cause.message : 'The project brief could not be enabled.'; }
  finally { busy.value = false; }
}
</script>

<template>
  <AcornBox>
    <AcornStack>
      <AcornText><p>Project brief demo</p></AcornText>
      <AcornButton variant="secondary" size="sm"><button type="button" :disabled="busy" @click="checkPrompt">Check hosted prompt</button></AcornButton>
      <AcornText v-if="promptStatus"><p role="status">{{ promptStatus }}</p></AcornText>
      <AcornButton v-if="!installed" variant="primary" size="sm">
        <button type="button" :disabled="busy" @click="install">{{ busy ? 'Enabling…' : 'Enable project brief' }}</button>
      </AcornButton>
      <AcornText v-else><p role="status">Project brief is ready.</p><p>{{ projectBriefPrompt }}</p></AcornText>
      <AcornInlineAlert v-if="error" tone="critical"><div role="alert">{{ error }}</div></AcornInlineAlert>
    </AcornStack>
  </AcornBox>
</template>
