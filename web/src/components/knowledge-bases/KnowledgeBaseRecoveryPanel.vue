<script setup lang="ts">
import { computed, ref, shallowRef, watch } from "vue";
import {
  AcornBox,
  AcornButton,
  AcornStack,
  AcornTabs,
  type TabsChangeRequestDetail,
  type TabsElement,
} from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../AcornTypography";
import CollectionLoadingState from "../tables/CollectionLoadingState.vue";
import DrawerRegion from "../DrawerRegion.vue";
import CollectionDetailDrawer from "../CollectionDetailDrawer.vue";
import {
  KbRecoverySessionError,
  type KbRecoveryRepository,
  type CreationSource,
} from "../../lib/kb-recovery";

const props = defineProps<{
  repository: KbRecoveryRepository;
  records: readonly { id: string; name: string }[];
  targetLabel: string;
  returnTarget?: HTMLElement | null;
}>();
const emit = defineEmits<{ close: []; sessionEnded: [] }>();
const heading = ref<HTMLElement | null>(null);
const names = computed(() => new Map(props.records.map((record) => [record.id, record.name])));
const tabs = [
  { id: "kb_reindex", label: "Files" },
  { id: "kb_refresh", label: "Websites" },
] as const;
const source = ref<CreationSource>("kb_reindex");
const cursors = ref<(string | null)[]>([null]);
const refresh = ref(0);
const page = shallowRef<Awaited<ReturnType<KbRecoveryRepository["list"]>>>();
const failed = ref(false);
const date = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
function changeTab(event: CustomEvent<TabsChangeRequestDetail>) {
  const tab = tabs.find((item) => item.id === event.detail.value);
  if (!tab) return;
  (event.currentTarget as TabsElement).value = tab.id;
  source.value = tab.id;
  cursors.value = [null];
}
watch(
  [source, () => cursors.value.at(-1), refresh, () => props.repository],
  async ([kind, cursor, , repository], _, cleanup) => {
    const request = new AbortController();
    cleanup(() => request.abort());
    page.value = undefined;
    failed.value = false;
    try {
      const result = await repository.list(kind, cursor ?? null, request.signal);
      if (!request.signal.aborted) page.value = result;
    } catch (error) {
      if (request.signal.aborted) return;
      if (error instanceof KbRecoverySessionError) emit("sessionEnded");
      else failed.value = true;
    }
  },
  { immediate: true },
);
defineExpose({ focusHeading: () => heading.value?.focus({ preventScroll: true }) });
</script>
<template>
  <CollectionDetailDrawer
    label="Creation activity"
    dismiss-label="Close creation activity"
    :initial-focus="heading"
    :return-focus="returnTarget"
    @close="emit('close')"
  >
    <template #heading>
      <AcornHeading size="sm">
        <h2 data-acorn-drawer-title ref="heading" tabindex="-1">Creation activity</h2>
      </AcornHeading>
    </template>
    <AcornTabs
      class="surface-tabs"
      label="Creation source"
      :value="source"
      controlled
      @tabs-change-request="changeTab"
    >
      <div data-acorn-tabs-list="underline">
        <button v-for="tab in tabs" :key="tab.id" type="button" :data-acorn-tabs-tab="tab.id">
          {{ tab.label }}
        </button>
      </div>
      <div data-acorn-tabs-panels>
        <section v-for="tab in tabs" :key="tab.id" :data-acorn-tabs-panel="tab.id">
          <DrawerRegion v-if="source === tab.id">
            <AcornStack>
              <AcornText size="sm" tone="secondary">
                <p>{{ targetLabel }}</p>
              </AcornText>
              <AcornText v-if="failed" role="alert">
                <p>Couldn’t load creation activity.</p>
              </AcornText>
              <CollectionLoadingState v-else-if="!page" message="Loading creation activity…" />
              <AcornButton variant="secondary" size="sm">
                <button type="button" :disabled="!page && !failed" @click="refresh++">
                  {{ failed ? "Retry loading activity" : "Refresh activity" }}
                </button>
              </AcornButton>
              <template v-if="page">
                <AcornText v-if="!page.items.length">
                  <p>
                    {{
                      page.nextCursor || cursors.length > 1
                        ? "No creations on this page."
                        : "No creation activity yet."
                    }}
                  </p>
                </AcornText>
                <AcornBox v-for="item in page.items" :key="item.id">
                  <AcornStack>
                    <AcornHeading size="sm">
                      <h3>
                        {{
                          names.get(item.kbId) ??
                          (source === "kb_reindex" ? "File upload" : "Website crawl")
                        }}
                      </h3>
                    </AcornHeading>
                    <AcornText size="sm">
                      <p>
                        {{
                          item.status === "processing"
                            ? `Processing ${Math.round(item.percent)}%`
                            : item.status.charAt(0).toUpperCase() + item.status.slice(1)
                        }}
                        · {{ date.format(new Date(item.createdAt)) }}
                      </p>
                    </AcornText>
                  </AcornStack>
                </AcornBox>
                <div v-if="page.nextCursor || cursors.length > 1" class="kb-recovery-actions">
                  <AcornButton variant="secondary" size="sm">
                    <button type="button" :disabled="cursors.length === 1" @click="cursors.pop()">
                      Previous page
                    </button>
                  </AcornButton>
                  <AcornButton variant="secondary" size="sm">
                    <button
                      type="button"
                      :disabled="!page.nextCursor"
                      @click="cursors.push(page.nextCursor)"
                    >
                      Next page
                    </button>
                  </AcornButton>
                </div>
              </template>
            </AcornStack>
          </DrawerRegion>
        </section>
      </div>
    </AcornTabs>
  </CollectionDetailDrawer>
</template>
<style scoped>
.kb-recovery-actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--acorn-space-sm);
}
</style>
