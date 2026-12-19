<script setup lang="ts">
import { computed } from 'vue';
import { AcornButton, AcornForm, AcornFormField, AcornInput, AcornList, AcornResourceReference, AcornSearchInput, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import type { MentionSearch } from '../../lib/mentions-search';
const props = defineProps<{ controller: MentionSearch }>();
const state = computed(() => props.controller.view);
const caption = computed(() => {
  const run=state.value.submitted;
  if(!run)return '';
  const prefix=['results','empty'].includes(state.value.phase)?'Results':'Search';
  return `${prefix} for ${run.query ? `“${run.query}”` : 'all options'}`;
});
function enter(event: KeyboardEvent) {
  if(event.key==='Enter'&&!event.isComposing&&!event.repeat){event.preventDefault();void props.controller.run();}
}
</script>
<template>
  <section aria-label="Test search"><AcornStack>
    <AcornHeading size="sm"><h3>Test search</h3></AcornHeading>
    <AcornText size="sm" tone="secondary"><p>Search results appear beside the mention definition.</p></AcornText>
    <AcornForm layout="vertical" control-size="sm"><form @submit.prevent="controller.run"><div class="mention-search-controls">
      <AcornFormField label="Search mention options" class="mention-search-query"><AcornSearchInput clear-label="Clear test query"><AcornInput><input type="text" role="searchbox" name="mention-test-query" :value="state.query" @input="controller.setQuery(($event.target as HTMLInputElement).value)" @keydown="enter" /></AcornInput></AcornSearchInput></AcornFormField>
      <AcornButton variant="secondary" size="sm" :loading="state.phase==='loading'"><button type="submit">{{ state.phase==='loading'?'Searching':'Search' }}</button></AcornButton>
    </div></form></AcornForm>
    <AcornText v-if="state.submitted" size="sm" tone="secondary"><p>{{ caption }}</p></AcornText>
    <AcornText v-if="state.phase==='loading'" size="sm" role="status"><p>Searching…</p></AcornText>
    <AcornText v-else-if="state.phase==='error'" size="sm" role="alert"><p>{{ state.error }}</p></AcornText>
    <AcornText v-else-if="state.phase==='empty'" size="sm" role="status"><p>No options found.</p></AcornText>
    <template v-else-if="state.phase==='results' && state.submitted">
      <AcornText size="sm" role="status"><p>{{ state.options.length }} {{ state.options.length===1?'option':'options' }} found.</p></AcornText>
      <AcornList><ul aria-label="Search results"><li v-for="option in state.options" :key="option.id"><AcornStack>
        <AcornResourceReference intent="preview" :data-mention-type-id="state.submitted.isSystem?undefined:state.submitted.id" :data-mention-type-key="state.submitted.isSystem?undefined:state.submitted.key" :data-mention-system="state.submitted.isSystem?undefined:'dynamic'" :data-mention-type="state.submitted.key" :data-mention-option-id="option.id">
          <span><AppIcon name="page.mentions" data-acorn-button-icon="start" /><span data-acorn-resource-reference-label>{{ option.name }}</span></span>
        </AcornResourceReference>
        <AcornText v-if="option.subtitle?.trim()" size="sm" tone="secondary"><p>{{ option.subtitle.trim() }}</p></AcornText>
      </AcornStack></li></ul></AcornList>
    </template>
  </AcornStack></section>
</template>
<style scoped>
.mention-search-controls { display:flex; flex-wrap:wrap; align-items:end; gap:var(--acorn-space-sm); }
.mention-search-query { flex:1; min-inline-size:min(100%,12rem); }
</style>
