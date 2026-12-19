<script setup lang="ts">
import { computed } from "vue";
import { AcornBadge } from "@esconsulting-io/acorn-ui-vue";
import { AcornText } from "../AcornTypography";
import ItemDetailInformation from "../item-detail/ItemDetailInformation.vue";

const props = defineProps<{ scope: string; presentation?: "comparison" | "trace" }>();
const unavailable = computed(() => {
  if (props.scope === "Scope not recorded") return "Not recorded";
  if (props.scope === "Scope path unavailable") return "Path unavailable";
});
</script>

<template>
  <ItemDetailInformation v-if="!unavailable || presentation" :stacked="presentation === 'comparison'" flush
    :rows="[{ key: 'scope', label: 'Scope', value: unavailable || scope }]">
    <template v-if="unavailable" #value-scope>
      <AcornText v-if="presentation === 'comparison'"><span :title="unavailable"><span aria-hidden="true">—</span><span class="sr-only">{{ unavailable }}</span></span></AcornText>
      <AcornBadge v-else size="sm">{{ unavailable }}</AcornBadge>
    </template>
  </ItemDetailInformation>
</template>
