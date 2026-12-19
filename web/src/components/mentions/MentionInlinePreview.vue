<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { registerSourceCitation } from '@esconsulting-io/acorn-ui-elements';
import type { SourceCitationElement, SourceCitationValue } from '@esconsulting-io/acorn-ui-elements';
import { AcornBadge, AcornPanel } from '@esconsulting-io/acorn-ui-vue';
import { mentionPreviewUrl, type MentionHoverPreview, type MentionPreview } from '../../lib/mentions-preview';

const props = defineProps<{ preview: MentionPreview; hover: MentionHoverPreview | null }>();
const host = ref<HTMLElement | null>(null);
let citation: SourceCitationElement | null = null;

const citationValue = (): SourceCitationValue => {
  const target = mentionPreviewUrl(props.hover?.targetUrl);
  return {
    id: `mention:${props.preview.typeKey ?? props.preview.type}:${props.preview.optionId}`,
    label: props.preview.name,
    destination: target ? { kind: 'web', url: target } : { kind: 'host' },
    title: props.hover?.title ?? props.preview.name,
    source: props.hover?.sourceName,
    excerpt: props.hover?.description,
    preview: {
      kind: 'mention',
      image: mentionPreviewUrl(props.hover?.iconUrl),
      meta: props.hover?.secondaryMeta,
      badges: props.hover?.badges,
      details: props.hover?.detailRows,
    },
  };
};

function mountCitation(hostNode: HTMLElement | null) {
  if (!hostNode || citation) return;
  registerSourceCitation();
  citation = document.createElement('acorn-source-citation') as SourceCitationElement;
  citation.onActivate = () => {};
  citation.dataset.acornInlineCitation = '';
  citation.dataset.acornSourcePreviewPlacement = 'bottom-start';
  citation.value = citationValue();
  hostNode.append(citation);
}
onMounted(() => mountCitation(host.value));
watch(host, mountCitation, { flush: 'post' });
watch(() => [props.preview, props.hover] as const, () => {
  if (citation) citation.value = citationValue();
}, { deep: true });
onBeforeUnmount(() => {
  if (citation) {
    citation.value = null;
    citation.remove();
    citation = null;
  }
});
</script>

<template>
  <AcornPanel class="mention-inline-preview" label="Mention citation preview" dismiss-action="none" body-scroll="content">
    <div class="mention-inline-preview__content">
      <AcornBadge size="xs">
        <span ref="host" class="mention-inline-preview__citation" />
      </AcornBadge>
    </div>
  </AcornPanel>
</template>

<style scoped>
.mention-inline-preview { --app-surface-background: var(--acorn-app-subtle-background); --acorn-app-muted-background: var(--acorn-app-surface-background); --acorn-badge-neutral-background: var(--acorn-app-surface-background); --acorn-button-ghost-foreground: var(--acorn-app-foreground); block-size: 150px; min-inline-size: 0; }
.mention-inline-preview__content { display: grid; place-items: center; inline-size: 100%; block-size: 100%; min-inline-size: 0; }
.mention-inline-preview__citation { display: inline-flex; max-inline-size: 100%; }
</style>
