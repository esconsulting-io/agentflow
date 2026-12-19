import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from "vue";
import type { ConversationTopic, ConversationTopicOverview, ConversationTopicSettings, ConversationTopicWrite } from "../lib/responses/topics.ts";
import { readFailure, retryRead } from "../lib/read-recovery";
import { nextTopicColor, reservedTopicId, topicConflictMessage, TopicsAccessError, type TopicDraft, type TopicsRepository } from "../lib/conversation-topics";

export function useTopicsWorkspace(repository: () => TopicsRepository | undefined, visible: () => boolean) {
  const overview = shallowRef<ConversationTopicOverview | null>(null);
  const settings = ref<{ enabled: boolean; allow_creation: boolean; max_topics: string } | null>(null);
  const editor = shallowRef<TopicDraft | null>(null);
  const settingsError = ref(""), readError = ref(""), topicError = ref(""), editorError = ref("");
  const settingsNotice = ref(""), topicNotice = ref("");
  const denied = ref(false), loading = ref(false), busy = ref<"settings" | "topic" | null>(null);
  const pendingSettings = shallowRef<ConversationTopicSettings | null>(null);
  const pendingTopic = shallowRef<{ draft: TopicDraft; value: ConversationTopicWrite; previousIds: Set<string> } | null>(null);
  let lifetime = new AbortController();
  let activeView = false;

  const limit = computed(() => Number(settings.value?.max_topics));
  const invalidLimit = computed(() => Boolean(settings.value) && (!Number.isInteger(limit.value) || limit.value < 1 || limit.value > 100));
  const dirty = computed(() => Boolean(settings.value && overview.value && (
    settings.value.enabled !== overview.value.settings.enabled ||
    settings.value.allow_creation !== overview.value.settings.allow_creation ||
    limit.value !== overview.value.settings.max_topics
  )));
  const locked = computed(() => busy.value !== null || Boolean(pendingSettings.value || pendingTopic.value));

  function hydrateSettings(saved: ConversationTopicSettings) {
    settings.value = { ...saved, max_topics: String(saved.max_topics) };
  }
  function deny() {
    denied.value = true;
    overview.value = null;
    settings.value = null;
    editor.value = null;
    pendingSettings.value = null;
    pendingTopic.value = null;
  }
  function rejected(error: unknown) {
    const { status } = readFailure(error);
    return status !== undefined && status >= 400 && status < 500 && status !== 408;
  }
  function reset() {
    lifetime.abort();
    lifetime = new AbortController();
    overview.value = null;
    settings.value = null;
    editor.value = null;
    pendingSettings.value = null;
    pendingTopic.value = null;
    settingsError.value = readError.value = topicError.value = editorError.value = settingsNotice.value = topicNotice.value = "";
    busy.value = null;
    loading.value = denied.value = false;
    if (activeView) void load();
  }
  watch(repository, reset, { flush: "sync" });
  onBeforeUnmount(() => lifetime.abort());
  watch(visible, active => {
    activeView = active;
    if (active && !overview.value && !readError.value && !denied.value) void load();
    if (!active && !busy.value) editor.value = null;
  }, { immediate: true });

  async function load() {
    const repo = repository();
    if (!repo || loading.value) return;
    const { signal } = lifetime;
    loading.value = true;
    readError.value = "";
    try {
      const result = await retryRead(active => repo.read(active), signal);
      if (signal.aborted) return;
      overview.value = result;
      hydrateSettings(result.settings);
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof TopicsAccessError) deny();
      else readError.value = "Couldn’t load topics.";
    } finally {
      if (!signal.aborted) loading.value = false;
    }
  }

  async function checkSettings() {
    const repo = repository(), expected = pendingSettings.value;
    if (!repo || !expected) return;
    const { signal } = lifetime;
    try {
      const result = await repo.read(signal);
      if (signal.aborted) return;
      overview.value = result;
      pendingSettings.value = null;
      if (result.settings.enabled === expected.enabled && result.settings.allow_creation === expected.allow_creation &&
          result.settings.max_topics === expected.max_topics) {
        hydrateSettings(result.settings);
        settingsNotice.value = "Settings saved.";
        settingsError.value = "";
      } else settingsError.value = "Saved settings differ from your changes. Review your draft before saving again.";
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof TopicsAccessError) deny();
      else settingsError.value = "Couldn’t confirm which settings were saved.";
    }
  }

  async function saveSettings() {
    const repo = repository(), draft = settings.value;
    if (!repo || !draft || !dirty.value || invalidLimit.value || locked.value) return;
    const value = { ...draft, max_topics: limit.value };
    const { signal } = lifetime;
    busy.value = "settings";
    settingsError.value = settingsNotice.value = "";
    try {
      await repo.saveSettings(value, signal);
      if (!signal.aborted) {
        pendingSettings.value = value;
        await checkSettings();
      }
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof TopicsAccessError) deny();
      else if (rejected(error)) settingsError.value = "Couldn’t save settings." + topicConflictMessage(error);
      else {
        pendingSettings.value = value;
        settingsError.value = "Couldn’t confirm which settings were saved.";
      }
    } finally {
      if (!signal.aborted) busy.value = null;
    }
  }

  function openEditor(topic: ConversationTopic | undefined, trigger: HTMLElement) {
    if (!overview.value || locked.value || topic?.id === reservedTopicId) return;
    editorError.value = "";
    editor.value = {
      original: topic, name: topic?.name ?? "", description: topic?.description ?? "",
      color: topic?.color ?? nextTopicColor(overview.value.topics), returnFocus: trigger,
    };
  }

  async function checkTopic() {
    const repo = repository(), pending = pendingTopic.value;
    if (!repo || !pending) return;
    const { signal } = lifetime;
    try {
      const result = await repo.read(signal);
      if (signal.aborted) return;
      const preserveSettings = dirty.value;
      overview.value = result;
      if (!preserveSettings) hydrateSettings(result.settings);
      pendingTopic.value = null;
      const { draft, value, previousIds } = pending;
      const confirmed = result.topics.some(topic => (draft.original ? topic.id === draft.original.id : !previousIds.has(topic.id)) &&
        topic.name === value.name && topic.description === value.description &&
        topic.color.toUpperCase() === value.color && topic.active === value.active);
      if (confirmed) {
        topicNotice.value = "Topic saved.";
        topicError.value = "";
        if (!draft.original) return draft.returnFocus;
      } else {
        topicError.value = "The catalog doesn’t show the requested change. Review it before saving again.";
        if (activeView) {
          editorError.value = topicError.value;
          const original = result.topics.find(topic => topic.id === draft.original?.id);
          if (!draft.original || original) editor.value = { ...draft, original };
        }
      }
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof TopicsAccessError) deny();
      else topicError.value = "Couldn’t confirm the topic change.";
    }
  }

  async function finishSave(signal: AbortSignal, launcher?: HTMLElement) {
    if (signal.aborted) return;
    busy.value = null;
    if (!launcher) return;
    await nextTick();
    if (!signal.aborted && activeView && !editor.value && launcher.isConnected && launcher.ownerDocument.activeElement === launcher.ownerDocument.body) {
      launcher.focus({ preventScroll: true });
    }
  }

  async function saveTopic(value: ConversationTopicWrite) {
    const repo = repository(), draft = editor.value, current = overview.value;
    if (!repo || !draft || !current || locked.value) return;
    const { signal } = lifetime;
    busy.value = "topic";
    editorError.value = topicError.value = topicNotice.value = "";
    const pending = { draft, value, previousIds: new Set(current.topics.map(topic => topic.id)) };
    let launcher: HTMLElement | undefined;
    try {
      await repo.saveTopic(draft.original?.id, value, signal);
      if (!signal.aborted) {
        pendingTopic.value = pending;
        editor.value = null;
        launcher = await checkTopic();
      }
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof TopicsAccessError) deny();
      else if (rejected(error)) editorError.value = "Couldn’t save topic." + topicConflictMessage(error);
      else {
        pendingTopic.value = pending;
        editor.value = null;
        topicError.value = "Couldn’t confirm the topic change.";
      }
    } finally {
      await finishSave(signal, launcher);
    }
  }

  async function check(domain: "settings" | "topic") {
    if (busy.value) return;
    const { signal } = lifetime;
    busy.value = domain;
    let launcher: HTMLElement | undefined;
    try {
      if (domain === "settings") await checkSettings();
      else launcher = await checkTopic();
    } finally {
      await finishSave(signal, launcher);
    }
  }
  return {
    overview, settings, editor, settingsError, topicError, readError, editorError, settingsNotice, topicNotice,
    denied, loading, busy, pendingSettings, pendingTopic, invalidLimit, dirty, locked,
    load, saveSettings, openEditor, saveTopic, check,
  };
}
