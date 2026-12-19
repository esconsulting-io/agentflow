<script setup lang="ts">
import { AcornBadge, AcornButton, AcornCard, AcornContentSection, AcornInformationList, AcornInlineAlert, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import type { ConversationTopicProcessingStatus } from "../../lib/responses/topics.ts";
import { explorerIdentifier, explorerRoot } from "../../lib/admin-explorer-route";
import { AcornHeading, AcornText } from "../AcornTypography";

const props = defineProps<{
  processing: ConversationTopicProcessingStatus;
  link: (path: string) => string;
  demo: boolean;
  explorerSearch: string;
}>();
defineEmits<{ navigate: [event: MouseEvent, path: string] }>();
const format = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
const numberFormat = new Intl.NumberFormat();
const processingCounts = [
  { status: "succeeded", label: "Classified" },
  { status: "failed", label: "Failed" },
  { status: "too_large", label: "Oversized" },
  { status: "dispatching", label: "Awaiting confirmation" },
] as const;
function conversation(id: string) {
  return explorerRoot + (props.demo ? "/" : "/c/") + encodeURIComponent(id) + props.explorerSearch;
}
</script>

<template>
  <AcornContentSection role="region" aria-label="Collection status" layout="stacked" body-surface="plain">
    <AcornHeading slot="heading" size="lg"><h2>Collection status</h2></AcornHeading>
    <AcornCard>
      <AcornStack>
        <AcornInformationList layout="stacked" separators="none" value-width="full">
          <dl aria-label="Collection details">
            <div>
              <dt>Conversation processing</dt>
              <dd>
                <AcornBadge :tone="processing.cycle_pending ? 'warning' : 'neutral'" size="sm">
                  {{ processing.cycle_pending ? "Work pending" : "Idle" }}
                </AcornBadge>
              </dd>
            </div>
            <div v-for="{ status, label } in processingCounts" :key="status">
              <dt>{{ label }}</dt>
              <dd>{{ numberFormat.format(processing.status_counts[status] ?? 0) }}</dd>
            </div>
            <div>
              <dt>Schedule</dt>
              <dd>Runs every five minutes in batches of 10 until all eligible conversations are tagged once.</dd>
            </div>
            <div>
              <dt>Tagging eligibility</dt>
              <dd id="topics-eligibility">24 hours of inactivity</dd>
            </div>
            <div>
              <dt>New activity since</dt>
              <dd>
                <time :datetime="processing.activity_start_at.toISOString()">{{ format.format(processing.activity_start_at) }}</time>. Untouched historical conversations are excluded.
              </dd>
            </div>
            <div>
              <dt>Last collection cycle</dt>
              <dd>
                <time v-if="processing.last_run_at" :datetime="processing.last_run_at.toISOString()">{{ format.format(processing.last_run_at) }}</time>
                <template v-else>Collection has not run yet.</template>
              </dd>
            </div>
          </dl>
        </AcornInformationList>
        <AcornStack v-for="issue in processing.issues" :key="issue.conversation_id">
          <AcornText size="sm" tone="secondary"><p>{{ issue.error ?? "Awaiting a confirmed provider outcome." }}</p></AcornText>
          <div v-if="explorerIdentifier(issue.conversation_id)">
            <AcornButton variant="secondary" size="sm">
              <a :href="link(conversation(issue.conversation_id))" :aria-label="`Inspect conversation ${issue.conversation_id}`"
                @click="$emit('navigate', $event, conversation(issue.conversation_id))">Inspect conversation</a>
            </AcornButton>
          </div>
        </AcornStack>
        <AcornInlineAlert v-if="processing.last_error" tone="critical" announcement="off">
          <div data-acorn-inline-alert-message>
            <AcornText size="sm"><p>Last collection run needs attention</p></AcornText>
            <AcornText size="sm"><p>{{ processing.last_error }}</p></AcornText>
          </div>
        </AcornInlineAlert>
      </AcornStack>
    </AcornCard>
  </AcornContentSection>
</template>
