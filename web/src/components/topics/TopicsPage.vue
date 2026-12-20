<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { AcornButton, AcornForm, AcornFormField, AcornInlineAlert, AcornInput, AcornPageContent, AcornStack, AcornSwitch } from "@esconsulting-io/acorn-ui-vue";
import type { useTopicsWorkspace } from "../../composables/useTopicsWorkspace";
import type { TopicsRepository } from "../../lib/conversation-topics";
import { routedViews } from "../../lib/routed-views";
import { topicAnalyticsPath } from "../../lib/topic-analytics";
import { AcornText } from "../AcornTypography";
import LoadingStatus from "../LoadingStatus.vue";
import SettingsSection from "../settings/SettingsSection.vue";
import TaggingModelForm from "./TaggingModelForm.vue";
import TopicCatalog from "./TopicCatalog.vue";
import TopicCollectionStatus from "./TopicCollectionStatus.vue";
import TopicEditor from "./TopicEditor.vue";

const props = defineProps<{ controller: ReturnType<typeof useTopicsWorkspace>; repository?: TopicsRepository; explorerSearch: string; link: (path: string) => string; demo: boolean }>();
const emit = defineEmits<{ navigate: [event: MouseEvent, path: string] }>();
const tabs = Object.entries(routedViews.topics.tabs).map(([id, { label }]) => ({ id, label }));
const page = { title: "Topics", headingId: "agents-page-heading" };
function tabFromLocation() {
  const hash = window.location.hash;
  return hash === "#configuration" || hash === "#overview" ? "configuration" : "catalog";
}
const activeTab = ref(tabFromLocation());
function changeTab(value: string | null) {
  if ((value !== "configuration" && value !== "catalog") || value === activeTab.value) return;
  activeTab.value = value;
  const url = new URL(window.location.href);
  url.hash = value === "configuration" ? "configuration" : "";
  window.history.replaceState(window.history.state, "", url);
}
function readTabFromLocation() {
  activeTab.value = tabFromLocation();
}
onMounted(() => window.addEventListener("hashchange", readTabFromLocation));
onBeforeUnmount(() => window.removeEventListener("hashchange", readTabFromLocation));

const {
  overview, settings, editor, settingsError, topicError, readError, editorError, settingsNotice, topicNotice,
  denied, loading, busy, pendingSettings, pendingTopic, invalidLimit, dirty, locked,
  load, saveSettings, openEditor, saveTopic, check,
} = props.controller;

const recovery = computed(() => {
  if (pendingSettings.value && settingsError.value) {
    return { operation: "settings", message: settingsError.value, action: "Check saved settings" } as const;
  }
  if (pendingTopic.value && topicError.value) {
    return { operation: "topic", message: topicError.value, action: "Check topic catalog" } as const;
  }
});
function checkPendingWrite(operation: "settings" | "topic") {
  changeTab(operation === "settings" ? "configuration" : "catalog");
  void check(operation);
}
</script>

<template>
  <AcornPageContent :value="page" :tabs="repository && !denied ? tabs : []" :active-tab="activeTab"
    tabs-label="Topics sections" @tabs-change-request="changeTab($event.detail.value)">
    <template v-if="repository && !denied && !loading && overview && !readError" #title-actions>
      <AcornButton variant="secondary">
        <a :href="link(topicAnalyticsPath)" @click="emit('navigate', $event, topicAnalyticsPath)">Go to analytics</a>
      </AcornButton>
    </template>
    <template #controls>
      <AcornInlineAlert v-if="recovery" tone="critical" announcement="assertive">
        <div data-acorn-inline-alert-message><p>{{ recovery.message }}</p></div>
        <div data-acorn-inline-alert-actions>
          <AcornButton variant="secondary" size="sm">
            <button type="button" :disabled="Boolean(busy)" @click="checkPendingWrite(recovery.operation)">{{ recovery.action }}</button>
          </AcornButton>
        </div>
      </AcornInlineAlert>
      <LoadingStatus v-else-if="busy === 'settings' && activeTab === 'catalog'" message="Saving tagging settings…" />
      <LoadingStatus v-else-if="busy === 'topic' && activeTab === 'configuration'" message="Saving topic…" />
    </template>
    <template #default="{ tab }">
      <AcornText v-if="!repository || denied" role="alert"><p>Only tenant administrators can manage topics.</p></AcornText>
      <template v-else-if="loading || !overview || readError">
        <template v-if="tab === activeTab">
          <AcornInlineAlert v-if="readError" tone="critical" announcement="assertive">
            <div data-acorn-inline-alert-message><p>{{ readError }}</p></div>
            <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="load">Retry</button></AcornButton></div>
          </AcornInlineAlert>
          <LoadingStatus view v-else message="Loading topics…" />
        </template>
      </template>
      <AcornStack v-else-if="tab === 'configuration' && settings" gap="xl">
        <TopicCollectionStatus :processing="overview.processing" :link="link" :explorer-search="explorerSearch" :demo="demo" @navigate="(event, path) => emit('navigate', event, path)" />
        <SettingsSection title="Conversation tagging" variant="card">
          <div class="topic-tagging-fields settings-field-layout" data-acorn-settings-rows>
            <AcornForm layout="horizontal" control-size="md">
              <form data-acorn-settings-widths aria-label="Conversation tagging" novalidate @submit.prevent="saveSettings">
                <AcornStack>
                  <div class="topic-switch-field">
                    <AcornSwitch>
                      <input id="topics-enabled" v-model="settings.enabled" type="checkbox" role="switch" :disabled="locked"
                        aria-describedby="topics-eligibility">
                      <label for="topics-enabled">Tag conversations across this tenant</label>
                    </AcornSwitch>
                  </div>
                  <div class="topic-switch-field">
                    <AcornStack gap="xs">
                      <label for="topics-auto-create">
                        <AcornText><span>Create new topics</span></AcornText>
                      </label>
                      <AcornText size="sm" tone="secondary"><span id="topics-discovery">Discover topics when none in the catalog fits.</span></AcornText>
                    </AcornStack>
                    <AcornSwitch>
                      <input id="topics-auto-create" v-model="settings.allow_creation" type="checkbox" role="switch" :disabled="locked"
                        aria-describedby="topics-discovery">
                    </AcornSwitch>
                  </div>
                  <AcornInput>
                    <AcornFormField label="Active topic limit" help-text="Includes the reserved Other category."
                      :error-message="invalidLimit ? 'Enter a whole number from 1 to 100.' : undefined">
                      <input id="topics-limit" :value="settings.max_topics" type="number" min="1" max="100" step="1" required :disabled="locked"
                        @input="settings.max_topics = ($event.target as HTMLInputElement).value">
                    </AcornFormField>
                  </AcornInput>
                  <AcornInlineAlert v-if="settingsError && !pendingSettings" tone="critical" announcement="assertive">
                    <div data-acorn-inline-alert-message>
                      <AcornText size="sm"><p>{{ settingsError }}</p></AcornText>
                      <AcornText v-if="settingsError === 'Couldn’t save settings.'" size="sm"><p>Your changes are still here. Try saving again.</p></AcornText>
                    </div>
                  </AcornInlineAlert>
                  <AcornText v-if="settingsNotice && !dirty" size="sm" role="status"><p>{{ settingsNotice }}</p></AcornText>
                  <AcornText v-if="dirty && !pendingSettings" size="sm" tone="secondary"><p>Unsaved changes</p></AcornText>
                  <div>
                    <AcornButton variant="primary" :loading="busy === 'settings'">
                      <button type="submit" :disabled="locked || !dirty || invalidLimit">Save settings</button>
                    </AcornButton>
                  </div>
                </AcornStack>
              </form>
            </AcornForm>
            <TaggingModelForm :repository="repository" :active="activeTab === 'configuration'" layout="horizontal" />
          </div>
        </SettingsSection>
      </AcornStack>
      <AcornStack v-else-if="tab === 'catalog'">
        <AcornInlineAlert v-if="topicError && !pendingTopic" tone="critical" announcement="assertive">
          <div data-acorn-inline-alert-message><p>{{ topicError }}</p></div>
        </AcornInlineAlert>
        <AcornText v-if="topicNotice" size="sm" role="status"><p>{{ topicNotice }}</p></AcornText>
        <TopicCatalog :topics="overview.topics" :locked="locked" @open="openEditor" />
      </AcornStack>
    </template>
  </AcornPageContent>
  <TopicEditor v-model="editor" :busy="busy === 'topic'" :error="editorError" @save="saveTopic" @close="editor = null" />
</template>

<style scoped>
.topic-tagging-fields {
  container-type: inline-size;
}

.topic-switch-field {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  align-items: center;
  gap: var(--acorn-space-xs) var(--acorn-space-md);
}

.topic-switch-field > acorn-switch {
  justify-self: start;
}

@container (min-width: 32rem) {
  .topic-switch-field {
    grid-template-columns: minmax(0, 1fr) auto;
  }
}
</style>
