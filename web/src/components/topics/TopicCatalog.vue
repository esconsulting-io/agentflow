<script setup lang="ts">
import { computed } from "vue";
import { AcornBadge, AcornButton, AcornContentSection, AcornDataTable, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import type { AcornDataTableInstance, DataTableValue } from "@esconsulting-io/acorn-ui-vue";
import type { ConversationTopic } from "../../lib/responses/topics.ts";
import { AcornHeading, AcornText } from "../AcornTypography";
import TableRecordIdentity from "../tables/TableRecordIdentity.vue";
import { reservedTopicId } from "../../lib/conversation-topics";

const props = defineProps<{ topics: ConversationTopic[]; locked: boolean }>();
const emit = defineEmits<{ open: [topic: ConversationTopic | undefined, trigger: HTMLElement] }>();
const TopicDataTable = AcornDataTable as new () => AcornDataTableInstance<ConversationTopic>;
const table = computed<DataTableValue<ConversationTopic>>(() => ({
  label: "Topic catalog",
  identitySize: "compact",
  rows: props.topics,
  rowKey: topic => topic.id,
  columns: [
    { id: "name", label: "Name", identity: true, value: topic => topic.name, responsivePriority: "primary" },
    { id: "description", label: "Definition", value: topic => topic.description, responsivePriority: "secondary" },
    { id: "status", label: "Status", value: topic => topic.id === reservedTopicId ? "Reserved" : topic.active ? "Active" : "Archived", responsivePriority: "primary" },
  ],
  captionVisibility: "visually-hidden",
  responsive: "priority",
  rowActivation: !props.locked,
  emptyMessage: "No topics yet.",
}));
</script>

<template>
  <AcornContentSection layout="stacked" body-surface="plain">
    <AcornHeading slot="heading" size="lg"><h2>Topic catalog</h2></AcornHeading>
    <AcornButton slot="actions" variant="primary" size="sm">
      <button type="button" :disabled="locked" @click="emit('open', undefined, $event.currentTarget as HTMLElement)">Add topic</button>
    </AcornButton>
    <AcornStack>
      <AcornText v-if="topics.length === 1 && topics[0]?.id === reservedTopicId" size="sm" tone="secondary">
        <p>Topics will be discovered from conversations on scheduled runs.</p>
      </AcornText>
      <TopicDataTable :value="table">
        <template #cell="{ row, columnId, value }">
          <TableRecordIdentity v-if="columnId === 'name'" :name="row.name" :action-label="row.id === reservedTopicId ? undefined : row.name"
            :disabled="locked" @activate="emit('open', row, $event.currentTarget as HTMLElement)">
            <template #icon>
              <span v-if="/^#[\da-f]{6}$/i.test(row.color)" class="topic-color" :style="{ backgroundColor: row.color }" aria-hidden="true"></span>
            </template>
          </TableRecordIdentity>
          <AcornBadge v-else-if="columnId === 'status'" :tone="value === 'Active' ? 'success' : 'neutral'" size="sm">{{ value }}</AcornBadge>
          <AcornText v-else><span class="topic-definition">{{ value }}</span></AcornText>
        </template>
      </TopicDataTable>
    </AcornStack>
  </AcornContentSection>
</template>

<style scoped>
.topic-color { inline-size: var(--acorn-space-sm); block-size: var(--acorn-space-sm); flex: none; align-self: center; }
.topic-definition { overflow-wrap: anywhere; white-space: normal; }
</style>
