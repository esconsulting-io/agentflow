# Vue artifact renderer contract

## Required structure

Create a Vue 3 `<script setup lang="ts">` single-file component with:

```vue
<script setup lang="ts">
import { computed } from 'vue';
import SContentSection from '@components/UI/LayoutAndStructure/DataDisplay/ContentStructure/SContentSection.vue';
import SStackedList from '@components/UI/LayoutAndStructure/DataDisplay/StackedLists/SStackedList.vue';
import { useArtifactData } from '../useArtifactData';
import ActionArtifactPanelLayout from '../ActionArtifactPanelLayout.vue';

const props = defineProps<{ artifactId: string }>();
const { content } = useArtifactData({
  artifactId: computed(() => props.artifactId),
});
</script>

<template>
  <ActionArtifactPanelLayout>
    <SStackedList gap-size="default">
      <SContentSection content-section-title="Summary">
        <template #baseContentBody>
          <!-- render the documented content fields -->
        </template>
      </SContentSection>
    </SStackedList>
  </ActionArtifactPanelLayout>
</template>
```

- Use `SStackedList`, `SContentSection`, `SSlat`, `SLozenge`, `SMetric`, tables, charts, and existing SComponents
  when they match the information.
- Use `SLoadingState`, `SEmptyState`, and `SContentShowLoadEmpty` for component-owned states when needed.
- Use exact `@components` and relative imports already established by nearby action artifacts.
- Keep local CSS limited to artifact-specific layout or visualization. Use Syncly tokens and typography utilities.
- Use `ActionArtifactPanelLayout` as the root so the renderer owns one scrolling body inset.
- Do not add an outer card, duplicate title, close button, or second padding wrapper. The chat shell owns its chrome.
- Do not fetch data or add actions unless the artifact description explicitly requires them.
- Do not normalize, alias, or silently repair content fields. Render the documented example-content contract.

## Registry and example projection

The pull-request action derives these additions automatically from `artifact_type_id` and does not require them in
the draft:

```ts
artifact_type_id: llmXml(
  lazyActionArtifact(() => import('./components/ArtifactTypeIdTag.vue')),
),
```

```ts
artifact_type_id: {
  content: {
    // example_content
  },
},
```

## Visual draft

Make `preview_html` visually match the Vue component's hierarchy, spacing, labels, and sample values. Use only
self-contained HTML and CSS. The preview is for iteration in chat; it must not imply that the Vue component has
compiled or run.
