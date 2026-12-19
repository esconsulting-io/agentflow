<script setup lang="ts">
import {AcornFormField,AcornInput,AcornStack,AcornTextArea}from'@esconsulting-io/acorn-ui-vue';
import CreateFormDisclosure from '../CreateFormDisclosure.vue';
import type{KnowledgeBaseCreateDraft}from'../../lib/knowledge-base-create';
const props=defineProps<{draft:KnowledgeBaseCreateDraft;errors:Record<string,string>}>();
const settingsOpen=defineModel<boolean>('settingsOpen',{required:true});
const emit=defineEmits<{draft:[draft:KnowledgeBaseCreateDraft]}>();
function update(key:'websiteUrl'|'maxDepth'|'maxPages'|'crawlDelay'|'includePatterns'|'excludePatterns',event:Event){emit('draft',{...props.draft,[key]:(event.target as HTMLInputElement|HTMLTextAreaElement).value});}
</script>
<template>
 <AcornStack gap="--acorn-space-sm">
  <AcornInput><AcornFormField label="Website URL" :error-message="errors.websiteUrl??''"><input name="websiteUrl" type="text" inputmode="url" autocomplete="url" required :value="draft.websiteUrl" @input="update('websiteUrl',$event)"></AcornFormField></AcornInput>
  <CreateFormDisclosure v-model:open="settingsOpen" label="Crawl settings"
    :summary="draft.maxPages ? `Up to ${draft.maxPages} pages` : 'Default page limit'">
  <AcornStack>
  <div class="kb-crawl-limits">
   <AcornInput><AcornFormField label="Maximum depth" :error-message="errors.maxDepth??''"><input name="maxDepth" type="number" min="1" max="10" step="1" :value="draft.maxDepth" @input="update('maxDepth',$event)"></AcornFormField></AcornInput>
   <AcornInput><AcornFormField label="Maximum pages" :error-message="errors.maxPages??''"><input name="maxPages" type="number" min="1" max="100" step="1" :value="draft.maxPages" @input="update('maxPages',$event)"></AcornFormField></AcornInput>
   <AcornInput><AcornFormField label="Delay (seconds)" :error-message="errors.crawlDelay??''"><input name="crawlDelay" type="number" min="0.5" max="10" step="0.5" :value="draft.crawlDelay" @input="update('crawlDelay',$event)"></AcornFormField></AcornInput>
  </div>
  <AcornTextArea><AcornFormField label="Include URL patterns" help-text="Separate patterns with commas or new lines."><textarea name="includePatterns" rows="3" :value="draft.includePatterns" @input="update('includePatterns',$event)"></textarea></AcornFormField></AcornTextArea>
  <AcornTextArea><AcornFormField label="Exclude URL patterns" help-text="Separate patterns with commas or new lines."><textarea name="excludePatterns" rows="3" :value="draft.excludePatterns" @input="update('excludePatterns',$event)"></textarea></AcornFormField></AcornTextArea>
  </AcornStack>
  </CreateFormDisclosure>
 </AcornStack>
</template>
<style scoped>.kb-crawl-limits{display:flex;flex-wrap:wrap;gap:var(--acorn-space-md)}.kb-crawl-limits>*{min-inline-size:0;flex:1 1 140px}</style>
