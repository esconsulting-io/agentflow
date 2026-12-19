<script setup lang="ts">
import { formatModelName } from "../../../lib/model-display";
// P13 · Labelled read-only facts of a resource. Display content only: there is nothing to edit here.
import { AcornBadge, AcornInformationList, AcornList, AcornModelChip } from "@esconsulting-io/acorn-ui-vue";
import { AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import type { AppIconName } from "../../../lib/icons";
import type { DetailFact } from "../../../lib/agents/resource-details";

defineProps<{ label: string; facts: DetailFact[] }>();
const factIcons: Record<string, AppIconName> = {
  Availability: "field.availability", "Resource type": "page.artifacts", Tags: "field.tags", "Required tools": "page.tools",
  Opens: "field.display-mode", Review: "field.approval", Group: "field.tags", Source: "field.source", Approval: "field.approval",
  Status: "field.status", Updated: "field.date", Files: "page.files", Documents: "page.files", Chunks: "field.count",
  "Chunk size": "field.count", Overlap: "field.count", Chunking: "area.configuration", "Embedding model": "field.model", Reranker: "field.model",
  Checks: "field.stage", Runs: "field.execution-mode", "When it fails": "field.status", "Evaluated by": "field.evaluator",
};
</script>

<template>
  <AcornInformationList v-if="facts.length" separators="none" value-width="full">
    <dl :aria-label="label">
      <div v-for="fact in facts" :key="fact.term">
        <dt><span class="information-term"><AppIcon :name="factIcons[fact.term] || 'status.info'" />{{ fact.term }}</span></dt>
        <dd>
          <AcornList v-if="Array.isArray(fact.value)" direction="inline"><ul :aria-label="fact.term"><li v-for="entry in fact.value" :key="entry"><AcornText size="md"><span>{{ entry }}</span></AcornText></li></ul></AcornList>
          <AcornModelChip v-else-if="fact.presentation === 'model'" :model="fact.value" :label="formatModelName(fact.value)" overflow="wrap" />
          <AcornBadge v-else-if="fact.tone" :tone="fact.tone" size="sm">{{ fact.value }}</AcornBadge>
          <AcornText v-else size="md"><span>{{ fact.value }}</span></AcornText>
        </dd>
      </div>
    </dl>
  </AcornInformationList>
</template>
