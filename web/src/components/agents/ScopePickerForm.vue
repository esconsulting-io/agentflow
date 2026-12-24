<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import { legacyHierarchy, legacyCopy } from "../../lib/standalone-access";
import { holdStartupWhile } from "../../composables/startup-readiness";
import { computed, onBeforeUnmount, onMounted, ref, useId } from "vue";
import { AcornButton, AcornFormField, AcornInlineAlert, AcornSelect, AcornStack } from "@es-agentflow/acorn-ui-vue";
import type { SelectChangeRequestDetail, SelectElement } from "@es-agentflow/acorn-ui-vue";
import type { ScopeOption, ScopeProvider } from "../../lib/responses/resources/admin_scopes.ts";
import { AcornHeading, AcornText } from "../AcornTypography";
import { loadConfiguredScopeProvider, sameRef, validateDraftPath, workspaceAccessDenied } from "../../lib/workspace-scope";
import { accessDenied } from "../../lib/agents/aggregate-save";
import type { ScopeDirectory, WorkspaceContext } from "../../lib/workspace-scope";

const props = defineProps<{ directory: ScopeDirectory; active?: WorkspaceContext | null; initial?: boolean; initialActionLabel?:string; allowProviderSelection?:boolean }>();
const emit = defineEmits<{ apply: [context: WorkspaceContext]; cancel: []; /** The directory refused the caller: the host drops its invitation to choose. */ denied: [] }>();
const id = useId(), provider = ref<ScopeProvider | null>(null);
const providers = ref<ScopeProvider[]>([]), providerId = ref('');
const options = ref<ScopeOption[][]>([]), choices = ref<ScopeOption[]>([]);
const loading = ref(false), applying = ref(false), error = ref<string | null>(null);
/** The directory refused the caller (403): trying again cannot succeed, so Retry is not offered (Fix A). */
const denied = ref(false);
const parentChoice = "parent";
const fields = computed(() => options.value.map((items, index) => ({ items, index })).filter(field => field.items.length));
const summary = computed(() => choices.value.map(item => item.display_name || item.label).join(" / ") || "Tenant level");
const changed = computed(() => !props.active || provider.value?.provider_id !== props.active.provider.provider_id ||
  choices.value.length !== (props.active.path?.path.length ?? 0) || choices.value.some((choice, index) => !props.active?.path?.path[index] || !sameRef(choice.ref, props.active.path.path[index])));
let request: AbortController | null = null, revision = 0;
function begin() { request?.abort();request = new AbortController();return { signal: request.signal, revision: ++revision }; }
async function load() {
  const task = begin();loading.value = true;error.value = null;denied.value = false;provider.value = null;choices.value = [];options.value = [];
  try {
    let source: ScopeProvider | undefined;
    if (props.allowProviderSelection || props.active) {
      const available = await props.directory.providers(task.signal);
      if (task.revision !== revision) return;
      providers.value = available;
      source = available.find(item => item.provider_id === (providerId.value || props.active?.provider.provider_id));
      if (!source && props.allowProviderSelection && !providerId.value && !props.active) return;
      if (!source) throw new Error('Workspace hierarchy changed.');
    } else source = await loadConfiguredScopeProvider(props.directory, task.signal);
    if (task.revision !== revision) return;
    if (props.active && props.active.provider.provider_id !== source.provider_id) throw new Error("Workspace hierarchy changed.");
    provider.value = source;
    const activeSegments = props.active?.path?.segments ?? [];
    const activePath = props.active?.path?.path ?? [];
    if (activeSegments.length && activeSegments.length === activePath.length) {
      const depth = Math.min(source.levels.length, activeSegments.length + 1);
      const levelResults = await Promise.allSettled(
        Array.from({ length: depth }, (_, levelIndex) =>
          props.directory.options(source, levelIndex, activeSegments.slice(0, levelIndex), task.signal),
        ),
      );
      if (task.revision !== revision) return;
      for (let index = 0; index < levelResults.length; index++) {
        const result = levelResults[index];
        if (result.status === "rejected") throw result.reason;
        const items = result.value;
        options.value.push(items);
        const ref = activePath[index];
        if (!ref) break;
        const choice = items.find(item => !item.disabled && sameRef(item.ref, ref));
        if (!choice) throw new Error("Unavailable scope.");
        choices.value.push(choice);
      }
    } else {
      for (let index = 0; index < source.levels.length; index++) {
        const items = await props.directory.options(source, index, choices.value, task.signal);if (task.revision !== revision) return;
        options.value.push(items);
        const ref = props.active?.path?.path[index];if (!ref) break;
        const choice = items.find(item => !item.disabled && sameRef(item.ref, ref));if (!choice) throw new Error("Unavailable scope.");
        choices.value.push(choice);
      }
    }
  } catch (cause) { if (task.revision === revision && !task.signal.aborted) { denied.value = accessDenied(cause);if (denied.value) emit("denied");error.value = denied.value ? workspaceAccessDenied : "Couldn’t load authorized workspaces. Check your session and access, then retry."; } }
  finally { if (task.revision === revision) loading.value = false; }
}
async function changeScope(index: number, value: string) {
  const choice = options.value[index]?.find(item => item.value === value && !item.disabled);
  if (value && !choice) return;
  const task = begin();choices.value = [...choices.value.slice(0, index), ...(choice ? [choice] : [])];options.value = options.value.slice(0, index + 1);error.value = null;loading.value = true;
  try {
    const source = provider.value;if (!choice || !source?.levels[index + 1]) return;
    const items = await props.directory.options(source, index + 1, choices.value, task.signal);if (task.revision === revision) options.value.push(items);
  } catch { if (task.revision === revision && !task.signal.aborted) error.value = "Couldn’t load child scopes. Choose the parent again to retry."; }
  finally { if (task.revision === revision) loading.value = false; }
}
function select(event: CustomEvent<SelectChangeRequestDetail>, index?: number) {
  const value = event.detail.value ?? "";(event.currentTarget as SelectElement).value = value || null;
  if (index === undefined) { providerId.value = value; void load(); return; }
  void changeScope(index, !value || value === parentChoice ? "" : JSON.parse(value));
}
async function apply() {
  if (!provider.value || loading.value || applying.value || error.value || !changed.value) return;
  const task = begin();applying.value = true;error.value = null;
  const source = provider.value, selected = [...choices.value];
  try {
    const context = await props.directory.resolve(source, selected.at(-1)?.ref ?? null, task.signal);
    if (task.revision !== revision || task.signal.aborted) return;
    validateDraftPath(context, selected);emit("apply", context);
  } catch { if (task.revision === revision && !task.signal.aborted) error.value = "This workspace could not be authorized or loaded. Check your access and try again."; }
  finally { if (task.revision === revision) applying.value = false; }
}
function retryLoad() { props.directory.invalidate?.(); void load(); }
function cancel() { request?.abort();revision++;emit("cancel"); }
onMounted(load);onBeforeUnmount(() => { request?.abort();revision++; });
holdStartupWhile(() => loading.value);
</script>

<template>
  <AcornStack>
    <AcornHeading size="sm"><h2 :id="`${id}-title`">{{ initial ? 'Choose a scope' : active && legacyHierarchy(active.provider) ? legacyCopy.switch : 'Switch scope' }}</h2></AcornHeading>
    <form @submit.prevent="apply"><AcornStack>
      <AcornFormField v-if="allowProviderSelection" label="Hierarchy provider"><AcornSelect :value="providerId || null" controlled size="sm" @select-change-request="select($event)"><select :id="`${id}-provider`" data-acorn-select-control :disabled="applying"><option value="" disabled>Choose a provider</option><option v-for="source in providers" :key="source.provider_id" :value="source.provider_id">{{ source.display_name || source.label }}</option></select></AcornSelect></AcornFormField>
      <div v-for="{ items, index } in fields" :key="index" class="workspace-scope-field"><label :for="`${id}-level-${index}`">{{ provider?.levels[index].label }}</label><AcornSelect :value="choices[index] ? JSON.stringify(choices[index].value) : parentChoice" controlled size="sm" @select-change-request="select($event, index)"><select :id="`${id}-level-${index}`" data-acorn-select-control :disabled="applying"><option :value="parentChoice">{{ index === 0 ? 'Tenant level' : `${provider?.levels[index - 1].label} level` }}</option><option v-for="item in items" :key="item.value" :value="JSON.stringify(item.value)" :disabled="item.disabled">{{ item.display_name || item.label }}</option></select></AcornSelect></div>
      <LoadingStatus v-if="loading" message="Loading authorized scopes…" />
      <AcornText v-if="!loading && !error && provider && !fields.length" size="sm"><p>No scopes are available below the tenant level.</p></AcornText>
      <AcornInlineAlert v-if="denied" tone="warning" announcement="assertive"><div data-acorn-inline-alert-message><p>{{ error }}</p></div></AcornInlineAlert>
      <AcornText v-else-if="error" size="sm" role="alert"><p>{{ error }}</p></AcornText>
      <AcornButton v-if="error && !denied" variant="secondary" size="sm"><button type="button" @click="retryLoad">Retry workspaces</button></AcornButton>
      <AcornText v-if="provider && !error" size="sm"><p>Selected context: <strong>{{ summary }}</strong></p></AcornText>
      <div class="workspace-scope-actions"><AcornButton v-if="!initial" variant="secondary" size="sm"><button type="button" @click="cancel">Cancel</button></AcornButton><AcornButton variant="primary" size="sm" :loading="applying"><button type="submit" :disabled="!provider || loading || applying || !!error || !changed">{{ initial ? initialActionLabel || 'Open agents' : 'Apply context' }}</button></AcornButton></div>
    </AcornStack></form>
  </AcornStack>
</template>
