<script setup lang="ts">
import { holdStartupWhile } from "../../composables/startup-readiness";
import {
  AcornBadge, AcornButton, AcornForm, AcornFormField, AcornInlineAlert, AcornInput, AcornMainContent, AcornMainWorkArea, AcornSelect, AcornStack, AcornSurfaceHeader,
} from "@esconsulting-io/acorn-ui-vue";
import type { SelectChangeRequestDetail, SelectElement } from "@esconsulting-io/acorn-ui-vue";
import type { ScopeOption, ScopeProvider } from "../../lib/responses/resources/admin_scopes.ts";
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowReactive, shallowRef, useId } from "vue";
import type { AssignableScope, ScopeAdmin, ScopeGrant } from "../../lib/standalone-access";
import { ScopeAdminError, standaloneProvider } from "../../lib/standalone-access";
import type { ScopeDirectory } from "../../lib/workspace-scope";
import { AcornHeading, AcornText } from "../AcornTypography";
import CreateDialog from "../CreateDialog.vue";

const props = defineProps<{ admin: ScopeAdmin; directory: ScopeDirectory; tenantLabel?: string; canChangeTenant: boolean }>();
const emit = defineEmits<{ back: []; changeTenant: []; signOut: [] }>();

const fields = [
  { id: "product", label: "Product" },
  { id: "division", label: "Division" },
  { id: "team", label: "Team" },
] as const;

const id = useId();
const provider = shallowRef<ScopeProvider | null>(null);
const branches = shallowRef<ScopeOption[][]>([]);
const selected = shallowRef<ScopeOption[]>([]);
type ScopeCreation = { index: number; key: string; source: HTMLButtonElement };
type ScopeWrite = { name: string; previousIds: Set<string>; accepted: boolean };
const scopeCreation = shallowRef<ScopeCreation | null>(null);
const pendingScopeWrites = shallowReactive(new Map<string, ScopeWrite>());
const pendingScope = computed(() => scopeCreation.value && pendingScopeWrites.get(scopeCreation.value.key));
const scopeDraftName = ref("");
const scopeCreateMessage = ref("");
const scopeName = ref<HTMLInputElement | null>(null);
const subject = ref("");
const checkedSubject = ref<string | null>(null);
const grants = shallowRef<ScopeGrant[]>([]);
const busy = ref(false);
const error = ref("");
const status = ref("");
const target = computed(() => selected.value.length > 1 ? selected.value.at(-1) : undefined);
const subjectValid = computed(() => !!subject.value.trim() && !subject.value.trim().endsWith("@clients"));
const currentGrant = computed(() => checkedSubject.value === subject.value.trim() && target.value
  ? grants.value.find(grant => grant.scope_id === target.value?.ref.scope_id &&
      grant.scope_type === target.value?.ref.scope_type)
  : undefined);
const inheritedFrom = computed(() => {
  const division = selected.value[1];
  if (target.value?.ref.scope_type === "team" && division && grants.value.some(grant =>
    grant.scope_type === "division" && grant.scope_id === division.ref.scope_id)) {
    return division.display_name || division.label;
  }
});
let request: AbortController | undefined;

async function run(operation: (signal: AbortSignal) => Promise<void>, failure: string | ((cause: unknown) => string)) {
  if (busy.value) return;
  const controller = request = new AbortController();
  busy.value = true;
  error.value = "";
  status.value = "";
  try {
    await operation(controller.signal);
  } catch (cause) {
    if (!controller.signal.aborted) error.value = typeof failure === "string" ? failure : failure(cause);
  } finally {
    if (request === controller) busy.value = false;
  }
}

async function loadScopes() {
  props.directory.invalidate?.();
  provider.value = null;
  branches.value = [];
  selected.value = [];
  clearLookup();
  await run(async signal => {
    const providers = await props.directory.providers(signal);
    const configured = providers.find(item => item.provider_id === standaloneProvider);
    if (configured?.levels.map(level => level.id).join("/") !== "product/division/team") {
      throw new Error("Standalone hierarchy unavailable.");
    }
    const products = await props.directory.options(configured, 0, [], signal);
    signal.throwIfAborted();
    provider.value = configured;
    branches.value = [products];
  }, "Couldn’t load the scope directory. Check your tenant admin access and retry.");
}

function clearLookup() {
  checkedSubject.value = null;
  grants.value = [];
}

function choose(index: number, event: CustomEvent<SelectChangeRequestDetail>) {
  if (busy.value || !provider.value) return;
  const current = provider.value;
  const choice = branches.value[index].find(item => item.value === event.detail.value && !item.disabled);
  (event.currentTarget as SelectElement).value = choice?.value ?? null;
  selected.value = [...selected.value.slice(0, index), ...(choice ? [choice] : [])];
  branches.value = branches.value.slice(0, index + 1);
  const user = checkedSubject.value;
  void run(async signal => {
    const [children, nextGrants] = await Promise.all([
      choice && index + 1 < fields.length ? props.directory.options(current, index + 1, selected.value, signal) : Promise.resolve(null),
      user ? props.admin.grants(user, signal) : Promise.resolve(null),
    ]);
    signal.throwIfAborted();
    if (children) branches.value = [...branches.value, children];
    if (nextGrants) grants.value = nextGrants;
  }, "Couldn’t load child scopes. Select the parent again or reload scopes.");
}

function scopeWriteMessage(index: number, attempt: ScopeWrite) {
  const label = fields[index].label.toLowerCase();
  return attempt.accepted
    ? `The ${label} was created. Check saved scopes to refresh the list.`
    : `Couldn’t confirm that the ${label} was created. Check saved scopes before retrying.`;
}

function openScopeCreation(index: number, source: HTMLButtonElement) {
  const key = JSON.stringify([index, ...selected.value.slice(0, index).map(item => item.ref.scope_id)]);
  const pending = pendingScopeWrites.get(key);
  scopeDraftName.value = pending?.name ?? "";
  scopeCreateMessage.value = pending ? scopeWriteMessage(index, pending) : "";
  scopeCreation.value = { index, key, source };
}

function writeRejected(cause: unknown) {
  return cause instanceof ScopeAdminError && cause.status >= 400 && cause.status < 500
    && cause.status !== 408 && cause.status !== 429;
}

async function verifyScopeWrite(creation: ScopeCreation, current: ScopeProvider, parents: ScopeOption[],
  attempt: ScopeWrite, signal: AbortSignal) {
  const index = creation.index;
  try {
    const items = await props.directory.options(current, index, parents, signal);
    signal.throwIfAborted();
    branches.value = branches.value.map((branch, position) => position === index ? items : branch);
    if (!items.some(item => !attempt.previousIds.has(item.ref.scope_id)
      && (item.display_name || item.label).trim() === attempt.name)) {
      if (attempt.accepted) {
        scopeCreateMessage.value = scopeWriteMessage(index, attempt);
      } else {
        pendingScopeWrites.delete(creation.key);
        scopeCreateMessage.value = "No new scope with that name was found. Review the name and try again.";
      }
      return false;
    }
    pendingScopeWrites.delete(creation.key);
    status.value = `${fields[index].label} created.`;
    return true;
  } catch {
    if (!signal.aborted) scopeCreateMessage.value = "Couldn’t check saved scopes. Check again before retrying.";
    return false;
  }
}

async function finishScopeCreation(creation = scopeCreation.value) {
  await nextTick();
  if (!creation || scopeCreation.value !== creation) return;
  scopeCreation.value = null;
  await nextTick();
  if (creation.source.isConnected && !creation.source.disabled && document.activeElement === document.body) {
    creation.source.focus({ preventScroll: true });
  }
}

async function addScope() {
  const creation = scopeCreation.value;
  const current = provider.value;
  const name = scopeDraftName.value.trim();
  if (!creation || !current || !name || busy.value || pendingScope.value) return;
  const index = creation.index;
  const options = branches.value[index];
  const parents = selected.value.slice(0, index);
  if (!options || parents.length !== index) return;
  const field = fields[index];
  const attempt: ScopeWrite = { name, previousIds: new Set(options.map(item => item.ref.scope_id)), accepted: false };

  scopeCreateMessage.value = "";
  let saved = false;
  await run(async signal => {
    try {
      if (field.id === "product") {
        await props.admin.createProduct(name, signal);
      } else {
        await props.admin.createScope(field.id, name, parents[0].ref.scope_id,
          field.id === "team" ? parents[1].ref.scope_id : null, signal);
      }
      signal.throwIfAborted();
    } catch (cause) {
      if (signal.aborted) return;
      if (writeRejected(cause)) {
        scopeCreateMessage.value = `Couldn’t create the ${field.label.toLowerCase()}. Review the name and try again.`;
      } else {
        props.directory.invalidate?.();
        pendingScopeWrites.set(creation.key, attempt);
        scopeCreateMessage.value = scopeWriteMessage(index, attempt);
      }
      return;
    }
    attempt.accepted = true;
    pendingScopeWrites.set(creation.key, attempt);
    props.directory.invalidate?.();
    saved = await verifyScopeWrite(creation, current, parents, attempt, signal);
  }, "Couldn’t finish creating the scope.");
  if (saved) await finishScopeCreation(creation);
}

async function checkSavedScopes() {
  const creation = scopeCreation.value;
  const current = provider.value;
  const pending = pendingScope.value;
  if (!creation || !current || !pending || busy.value) return;
  let saved = false;
  await run(async signal => {
    props.directory.invalidate?.();
    saved = await verifyScopeWrite(creation, current, selected.value.slice(0, creation.index), pending, signal);
  }, "Couldn’t finish checking saved scopes.");
  if (saved) await finishScopeCreation(creation);
}

function lookupUser() {
  if (!subjectValid.value || busy.value) return;
  const user = subject.value.trim();
  clearLookup();
  void run(async signal => {
    grants.value = await props.admin.grants(user, signal);
    checkedSubject.value = user;
  }, cause => cause instanceof ScopeAdminError && cause.status === 404
    ? "Scope assignments are unavailable on this AgentFlow API."
    : "Couldn’t load assignments for this user. Check the Auth0 user ID and retry.");
}

function changeAccess(enabled: boolean) {
  const scope = target.value;
  const user = subject.value.trim();
  if (!scope || !user || checkedSubject.value !== user || busy.value) return;
  const grant = { subject: user, scope_type: scope.ref.scope_type as AssignableScope, scope_id: scope.ref.scope_id };
  void run(async signal => {
    try {
      await props.admin.changeGrant(grant, enabled, signal);
    } catch (cause) {
      props.directory.invalidate?.();
      clearLookup();
      throw cause;
    }
    props.directory.invalidate?.();
    grants.value = enabled
      ? [...grants.value, grant]
      : grants.value.filter(item => item.scope_id !== grant.scope_id || item.scope_type !== grant.scope_type);
    status.value = enabled ? "Direct access granted." : "Direct access revoked.";
  }, "Couldn’t confirm the assignment change. Check access again before retrying.");
}

onMounted(loadScopes);
onBeforeUnmount(() => request?.abort());
holdStartupWhile(() => busy.value);
</script>

<template>
  <main class="scope-management" aria-labelledby="scopes-heading" :aria-busy="busy">
    <AcornMainWorkArea variant="shell-navigation" landmark="embedded" main-content-scroll="auto">
      <template #surface-header>
        <AcornSurfaceHeader>
          <AcornHeading size="sm" slot="heading"><h1 id="scopes-heading">Scopes</h1></AcornHeading>
          <div slot="actions" class="scope-actions">
            <AcornBadge v-if="tenantLabel" size="sm">{{ tenantLabel }}</AcornBadge>
            <AcornButton variant="ghost" size="sm"><button type="button" @click="emit('back')">Back to agents</button></AcornButton>
            <AcornButton v-if="canChangeTenant" variant="ghost" size="sm"><button type="button" @click="emit('changeTenant')">Change tenant</button></AcornButton>
            <AcornButton variant="ghost" size="sm"><button type="button" @click="emit('signOut')">Sign out</button></AcornButton>
          </div>
        </AcornSurfaceHeader>
      </template>

      <template #main-content>
        <AcornMainContent variant="constrained">
          <AcornStack>
            <AcornText v-if="busy" size="sm" role="status"><p>Working…</p></AcornText>
            <AcornText v-if="status" size="sm" role="status"><p>{{ status }}</p></AcornText>
            <AcornText v-if="error" size="sm" role="alert"><p>{{ error }}</p></AcornText>
            <AcornButton v-if="error" size="sm" variant="secondary"><button type="button" :disabled="busy" @click="loadScopes">Reload scopes</button></AcornButton>

            <template v-if="provider">
              <div class="scope-levels">
                <section v-for="(items, index) in branches" :key="fields[index].id" :aria-labelledby="`${id}-level-${index}`">
                  <AcornStack>
                    <AcornHeading size="sm"><h2 :id="`${id}-level-${index}`">{{ provider.levels[index].label }}</h2></AcornHeading>
                    <div v-if="items.length" class="scope-field">
                      <label :for="`${id}-choice-${index}`">{{ fields[index].label }}</label>
                      <AcornSelect size="sm" controlled :value="selected[index]?.value ?? null" @select-change-request="choose(index, $event)">
                        <select :id="`${id}-choice-${index}`" data-acorn-select-control :disabled="busy">
                          <option value="">Choose {{ fields[index].label.toLowerCase() }}</option>
                          <option v-for="item in items" :key="item.value" :value="item.value" :disabled="item.disabled">{{ item.display_name || item.label }}</option>
                        </select>
                      </AcornSelect>
                    </div>
                    <AcornButton size="sm" variant="secondary"><button type="button" aria-haspopup="dialog" :disabled="busy"
                      @click="openScopeCreation(index, $event.currentTarget as HTMLButtonElement)">Add {{ fields[index].label.toLowerCase() }}</button></AcornButton>
                  </AcornStack>
                </section>
              </div>

              <section v-if="target" :aria-labelledby="`${id}-access`">
                <AcornStack>
                  <AcornHeading size="sm"><h2 :id="`${id}-access`">Access to {{ target.display_name || target.label }}</h2></AcornHeading>
                  <form class="scope-field" @submit.prevent="lookupUser">
                    <label :for="`${id}-subject`">Auth0 user ID</label>
                    <AcornInput size="sm"><input :id="`${id}-subject`" v-model="subject" maxlength="255" required :disabled="busy" autocomplete="off" @input="clearLookup"></AcornInput>
                    <AcornText size="sm" tone="secondary"><p>Use the Auth0 user ID of an existing member of this tenant.</p></AcornText>
                    <AcornButton size="sm" variant="secondary"><button type="submit" :disabled="busy || !subjectValid">Check access</button></AcornButton>
                  </form>
                  <div v-if="checkedSubject" class="scope-field">
                    <AcornText size="sm"><p>{{ currentGrant ? 'Direct access granted.' : 'No direct assignment.' }}<template v-if="inheritedFrom"> Access is inherited from {{ inheritedFrom }}.</template></p></AcornText>
                    <AcornButton size="sm" variant="primary"><button type="button" :disabled="busy" @click="changeAccess(!currentGrant)">{{ currentGrant ? 'Revoke access' : 'Grant access' }}</button></AcornButton>
                  </div>
                </AcornStack>
              </section>
            </template>
          </AcornStack>
        </AcornMainContent>
      </template>
    </AcornMainWorkArea>
  </main>
  <CreateDialog v-if="scopeCreation" open :title="'Add ' + fields[scopeCreation.index].label.toLowerCase()"
    :form-id="`${id}-create-scope`" :submit-label="'Create ' + fields[scopeCreation.index].label.toLowerCase()"
    :busy="busy" :submit-disabled="!scopeDraftName.trim() || Boolean(pendingScope)" :initial-focus="scopeName"
    :return-focus="scopeCreation.source" @close="finishScopeCreation()">
    <AcornStack>
      <AcornForm layout="vertical"><form :id="`${id}-create-scope`" @submit.prevent="addScope">
        <AcornInput><AcornFormField :label="fields[scopeCreation.index].label + ' name'">
          <input ref="scopeName" v-model="scopeDraftName" maxlength="255" required :disabled="busy" :readonly="Boolean(pendingScope)"
            @input="scopeCreateMessage = ''">
        </AcornFormField></AcornInput>
      </form></AcornForm>
      <AcornInlineAlert v-if="scopeCreateMessage" tone="warning" announcement="assertive">
        <div data-acorn-inline-alert-message><p>{{ scopeCreateMessage }}</p></div>
        <div v-if="pendingScope" data-acorn-inline-alert-actions>
          <AcornButton size="sm" variant="secondary" :loading="busy">
            <button type="button" :disabled="busy" @click="checkSavedScopes">Check saved scopes</button>
          </AcornButton>
        </div>
      </AcornInlineAlert>
    </AcornStack>
  </CreateDialog>
</template>

<style scoped>
.scope-management { display: grid; block-size: 100%; min-block-size: 0; }
.scope-actions { display: flex; flex-wrap: wrap; align-items: center; gap: var(--acorn-space-sm); }
.scope-levels { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 220px), 1fr)); gap: var(--acorn-space-md); }
.scope-field { display: grid; justify-items: start; gap: var(--acorn-space-sm); }
.scope-field acorn-select, .scope-field acorn-input { inline-size: 100%; max-inline-size: 24rem; }
</style>
