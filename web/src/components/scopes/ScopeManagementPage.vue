<script setup lang="ts">
import { holdStartupWhile } from "../../composables/startup-readiness";
import {
  AcornBadge, AcornButton, AcornForm, AcornFormField, AcornInlineAlert, AcornInput, AcornMainContent, AcornMainWorkArea, AcornSelect, AcornStack, AcornSurfaceHeader,
} from "@es-agentflow/acorn-ui-vue";
import type { SelectChangeRequestDetail, SelectElement } from "@es-agentflow/acorn-ui-vue";
import type { ScopeOption, ScopeProvider } from "../../lib/responses/resources/admin_scopes.ts";
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowReactive, shallowRef, useId } from "vue";
import type { AssignableScope, ScopeAdmin, ScopeGrant } from "../../lib/standalone-access";
import { ScopeAdminError, legacyGrantSource, legacyHierarchy, managementFields } from "../../lib/standalone-access";
import { ManagementFailure, matchesRef, type GrantLookup, type Permissions } from "../../lib/scope-management.ts";
import type { ScopeDirectory } from "../../lib/workspace-scope";
import { AcornHeading, AcornText } from "../AcornTypography";
import CreateDialog from "../CreateDialog.vue";
import LoadingStatus from "../LoadingStatus.vue";

const props = defineProps<{ admin: ScopeAdmin; directory: ScopeDirectory; tenantLabel?: string; canChangeTenant: boolean }>();
const emit = defineEmits<{ back: []; changeTenant: []; signOut: [] }>();

const id = useId();
const provider = shallowRef<ScopeProvider | null>(null);
const permissions = shallowRef<Permissions>(new Map());
const legacy = ref(false);
const fields = computed(() => {
  const current = provider.value;
  if (!current) return [];
  if (legacy.value) return managementFields(current);
  return current.levels.map(level => {
    const actions = permissions.value.get(level.id) ?? [];
    return { id: level.id, label: level.label, create: actions.includes("create"),
      grant: actions.some(op => op === "grant" || op === "revoke" || op === "list_grants") };
  });
});
const branches = shallowRef<ScopeOption[][]>([]);
const selected = shallowRef<ScopeOption[]>([]);
type ScopeCreation = { rename?: ScopeOption; index: number; key: string; source: HTMLButtonElement };
type ScopeWrite = { conflict?: boolean; message?: string; savedId?: string; name: string; previousIds: Set<string>; accepted: boolean };
const scopeCreation = shallowRef<ScopeCreation | null>(null);
const pendingScopeWrites = shallowReactive(new Map<string, ScopeWrite>());
const pendingScope = computed(() => scopeCreation.value && pendingScopeWrites.get(scopeCreation.value.key));
const scopeDraftName = ref("");
const scopeCreateMessage = ref("");
const scopeName = ref<HTMLInputElement | null>(null);
const subject = ref("");
const checkedSubject = ref<string | null>(null);
const grants = shallowRef<ScopeGrant[]>([]);
type PendingAction = "scopes" | "children" | "lookup" | "grant" | "revoke" | "write";
const pending = ref<PendingAction | null>(null);
const busy = computed(() => pending.value !== null);
const error = ref("");
const status = ref("");
const target = computed(() => fields.value[selected.value.length - 1]?.grant ? selected.value.at(-1) : undefined);
const lookup = shallowRef<GrantLookup | null>(null);
const pendingAccess = shallowReactive(new Map<string, string>());
const accessKey = computed(() => JSON.stringify([subject.value.trim(), ...selected.value.map(item => item.ref)]));
const actions = computed(() => permissions.value.get(target.value?.level_id ?? "") ?? []);
const canList = computed(() => legacy.value || actions.value.includes("list_grants"));
const disabledPath = (count: number) => selected.value.slice(0, count).some(item => item.disabled);
const canCreate = (index: number) => fields.value[index].create && !disabledPath(index);
function revisionOf(item: ScopeOption) {
  const revision = item.metadata.revision;
  return typeof revision === "number" && Number.isSafeInteger(revision) && revision >= 0 ? revision : null;
}
const canRename = (index: number) => {
  const item = selected.value[index];
  return item && permissions.value.get(item.level_id)?.includes("rename") && !disabledPath(index + 1)
    && revisionOf(item) !== null;
};
const subjectValid = computed(() => !!subject.value.trim() && (!legacy.value || !subject.value.trim().endsWith("@clients")));
const currentGrant = computed(() => checkedSubject.value === subject.value.trim() && target.value
  ? grants.value.find(grant => grant.scope_id === target.value?.ref.scope_id &&
      grant.scope_type === target.value?.ref.scope_type)
  : undefined);
const inheritedFrom = computed(() => {
  if (!legacy.value) return lookup.value?.inherited_from.map(source => {
    const parent = selected.value.find(item => matchesRef(item.ref, source));
    return parent?.display_name || parent?.label;
  }).join(", ");
  return legacyGrantSource(selected.value, grants.value);
});
let request: AbortController | undefined;

async function run(action: PendingAction, operation: (signal: AbortSignal) => Promise<void>, failure: string | ((cause: unknown) => string)) {
  if (busy.value) return;
  const controller = request = new AbortController();
  pending.value = action;
  error.value = "";
  status.value = "";
  try {
    await operation(controller.signal);
  } catch (cause) {
    if (!controller.signal.aborted) error.value = typeof failure === "string" ? failure : failure(cause);
  } finally {
    if (request === controller) pending.value = null;
  }
}

async function loadScopes() {
  props.directory.invalidate?.();
  provider.value = null;
  branches.value = [];
  selected.value = [];
  clearLookup();
  await run("scopes", async signal => {
    const providers = await props.directory.providers(signal);
    signal.throwIfAborted();
    const configured = providers[0];
    if (providers.length !== 1 || !configured.levels.length) {
      status.value = "Scope management is not supported on this site.";
      return;
    }
    const support = await props.admin.management.support(configured, signal);
    signal.throwIfAborted();
    permissions.value = support ?? new Map();
    legacy.value = !support?.size && legacyHierarchy(configured);
    const roots = await props.directory.options(configured, 0, [], signal);
    signal.throwIfAborted();
    provider.value = configured;
    branches.value = [roots];
  }, "Couldn’t load the scope directory. Check your tenant admin access and retry.");
}

function clearLookup() {
  lookup.value = null;
  checkedSubject.value = null;
  grants.value = [];
}

function choose(index: number, event: CustomEvent<SelectChangeRequestDetail>) {
  if (busy.value || !provider.value) return;
  const current = provider.value;
  const choice = branches.value[index].find(item => item.value === event.detail.value && (!legacy.value || !item.disabled));
  (event.currentTarget as SelectElement).value = choice?.value ?? null;
  selected.value = [...selected.value.slice(0, index), ...(choice ? [choice] : [])];
  branches.value = branches.value.slice(0, index + 1);
  const user = legacy.value ? checkedSubject.value : null;
  if (!legacy.value) clearLookup();
  const loadsChildren = Boolean(choice && index + 1 < fields.value.length);
  void run(loadsChildren || !user ? "children" : "lookup", async signal => {
    const [children, nextGrants] = await Promise.all([
      loadsChildren ? props.directory.options(current, index + 1, selected.value, signal) : Promise.resolve(null),
      user ? props.admin.grants(user, signal) : Promise.resolve(null),
    ]);
    signal.throwIfAborted();
    if (children) branches.value = [...branches.value, children];
    if (nextGrants) grants.value = nextGrants;
  }, "Couldn’t load child scopes. Select the parent again or reload scopes.");
}

function scopeWriteMessage(index: number, attempt: ScopeWrite) {
  if (attempt.message) return attempt.message;
  const label = fields.value[index].label.toLowerCase();
  return attempt.accepted
    ? `The ${label} was created. Check saved scopes to refresh the list.`
    : `Couldn’t confirm that the ${label} was created. Check saved scopes before retrying.`;
}

function openScopeCreation(index: number, source: HTMLButtonElement, rename?: ScopeOption) {
  const key = JSON.stringify([provider.value?.provider_id, index, rename?.ref.scope_id, ...selected.value.slice(0, index).map(item => item.ref.scope_id)]);
  const pending = pendingScopeWrites.get(key);
  scopeDraftName.value = pending?.name ?? rename?.display_name ?? "";
  scopeCreateMessage.value = pending ? scopeWriteMessage(index, pending) : "";
  scopeCreation.value = { index, key, source, rename };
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
    const expected = creation.rename?.ref.scope_id ?? attempt.savedId;
    const found = items.find(item => (expected ? item.ref.scope_id === expected : !attempt.previousIds.has(item.ref.scope_id))
      && (item.display_name || item.label).trim() === attempt.name);
    if (creation.rename) {
      const refreshed = items.find(item => item.ref.scope_id === expected);
      selected.value = [...parents, ...(refreshed ? [refreshed] : [])];
      branches.value = branches.value.slice(0, index + 1);
      clearLookup();
      if (refreshed && index + 1 < current.levels.length) {
        const children = await props.directory.options(current, index + 1, selected.value, signal);
        signal.throwIfAborted();
        branches.value = [...branches.value, children];
      }
    }
    if (attempt.conflict) {
      pendingScopeWrites.delete(creation.key);
      await finishScopeCreation(creation);
      status.value = "Scopes reloaded. Review the saved values before making another change.";
      return false;
    }
    if (!found) {
      if (attempt.accepted) {
        scopeCreateMessage.value = scopeWriteMessage(index, attempt);
      } else {
        pendingScopeWrites.delete(creation.key);
        scopeCreateMessage.value = creation.rename ? "The saved name is different. Close and reopen to use the latest revision."
          : "No new scope with that name was found. Review the name and try again.";
        if (creation.rename) {
          await finishScopeCreation(creation);
          status.value = "The saved name is different. Review the current scope before trying again.";
        }
      }
      return false;
    }
    pendingScopeWrites.delete(creation.key);
    status.value = creation.rename ? "Scope renamed." : `${fields.value[index].label} created.`;
    return true;
  } catch {
    if (!signal.aborted) scopeCreateMessage.value = [attempt.message, "Couldn’t check saved scopes. Check again before retrying."].filter(Boolean).join(" ");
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
  const field = fields.value[index];
  const attempt: ScopeWrite = { name, previousIds: new Set(options.map(item => item.ref.scope_id)), accepted: false };

  scopeCreateMessage.value = "";
  let saved = false;
  await run("write", async signal => {
    try {
      const path = parents.map(item => item.ref);
      if (creation.rename) {
        const revision = revisionOf(creation.rename);
        if (revision === null || !canRename(index) || selected.value[index] !== creation.rename) return;
        await props.admin.management.rename([...path, creation.rename.ref], name, revision, signal);
        attempt.message = "Scope renamed. Check saved scopes to refresh the list.";
      } else if (canCreate(index)) {
        if (legacy.value) await props.admin.createScope(field.id, name, path, signal);
        else attempt.savedId = await props.admin.management.create(current.provider_id, field.id, name, path, signal);
      } else return;
      signal.throwIfAborted();
    } catch (cause) {
      if (signal.aborted) return;
      if (!legacy.value) {
        const failure = cause instanceof ManagementFailure ? cause : new ManagementFailure("unconfirmed", "The change could not be confirmed. Check saved scopes.");
        attempt.conflict = failure.outcome === "conflict";
        attempt.message = failure.message;
        scopeCreateMessage.value = failure.message;
        if (failure.outcome === "unconfirmed" || failure.outcome === "conflict") {
          props.directory.invalidate?.();
          pendingScopeWrites.set(creation.key, attempt);
        }
      } else if (writeRejected(cause)) {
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
  await run("write", async signal => {
    props.directory.invalidate?.();
    saved = await verifyScopeWrite(creation, current, selected.value.slice(0, creation.index), pending, signal);
  }, "Couldn’t finish checking saved scopes.");
  if (saved) await finishScopeCreation(creation);
}

function lookupUser() {
  if (!subjectValid.value || busy.value || !canList.value || !target.value) return;
  const user = subject.value.trim();
  clearLookup();
  void run("lookup", async signal => {
    if (legacy.value) grants.value = await props.admin.grants(user, signal);
    else {
      const saved = await props.admin.management.lookup(selected.value.map(item => item.ref), user, signal);
      signal.throwIfAborted();
      lookup.value = saved;
      pendingAccess.delete(accessKey.value);
    }
    checkedSubject.value = user;
  }, cause => !legacy.value ? "Couldn’t check access. Verify the sign-in ID and your permissions." : cause instanceof ScopeAdminError && cause.status === 404
    ? "Scope assignments are unavailable on this AgentFlow API."
    : "Couldn’t load assignments for this user. Check the Auth0 user ID and retry.");
}

function canChange(enabled: boolean) {
  return subjectValid.value && !pendingAccess.has(accessKey.value) && (!canList.value || checkedSubject.value === subject.value.trim())
    && actions.value.includes(enabled ? "grant" : "revoke") && (!enabled || !disabledPath(selected.value.length))
    && lookup.value?.direct !== enabled;
}

function changeManagedAccess(enabled: boolean) {
  if (busy.value || !canChange(enabled)) return;
  const path = selected.value.map(item => item.ref);
  const user = subject.value.trim();
  const key = accessKey.value;
  void run(enabled ? "grant" : "revoke", async signal => {
    try {
      await props.admin.management.change(path, user, enabled, signal);
      signal.throwIfAborted();
      clearLookup();
      status.value = enabled ? "Direct access granted." : "Direct access revoked. Inherited access may remain.";
    } catch (cause) {
      if (signal.aborted) return;
      const failure = cause instanceof ManagementFailure ? cause : new ManagementFailure("unconfirmed", "The change could not be confirmed.");
      if (failure.outcome === "unconfirmed" || failure.outcome === "conflict") {
        clearLookup();
        pendingAccess.set(key, failure.message + (canList.value ? " Check access to reload." : " Ask an administrator to verify the saved assignment."));
      } else error.value = failure.message;
    } finally {
      props.directory.invalidate?.();
    }
  }, "Couldn’t update access.");
}

function changeAccess(enabled: boolean) {
  if (!legacy.value) return;
  const scope = target.value;
  const user = subject.value.trim();
  if (!scope || !user || checkedSubject.value !== user || busy.value) return;
  const grant = { subject: user, scope_type: scope.ref.scope_type as AssignableScope, scope_id: scope.ref.scope_id };
  void run(enabled ? "grant" : "revoke", async signal => {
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
            <LoadingStatus v-if="pending === 'scopes'" view message="Loading scopes…" />
            <AcornText v-if="status" size="sm" role="status"><p>{{ status }}</p></AcornText>
            <AcornText v-if="error" size="sm" role="alert"><p>{{ error }}</p></AcornText>
            <AcornButton v-if="error" size="sm" variant="secondary"><button type="button" :disabled="busy" @click="loadScopes">Reload scopes</button></AcornButton>

            <template v-if="provider">
              <div class="scope-levels">
                <section v-for="(items, index) in branches" :key="fields[index].id" :aria-labelledby="`${id}-level-${index}`">
                  <AcornStack>
                    <AcornHeading v-if="legacy || !items.length" size="sm"><h2 :id="`${id}-level-${index}`">{{ provider.levels[index].label }}</h2></AcornHeading>
                    <div v-if="items.length" class="scope-field">
                      <label :id="legacy ? undefined : `${id}-level-${index}`" :for="`${id}-choice-${index}`">{{ fields[index].label }}</label>
                      <AcornSelect size="sm" controlled :value="selected[index]?.value ?? null" @select-change-request="choose(index, $event)">
                        <select :id="`${id}-choice-${index}`" data-acorn-select-control :disabled="busy">
                          <option value="">Choose {{ fields[index].label.toLowerCase() }}</option>
                          <option v-for="item in items" :key="item.value" :value="item.value" :disabled="legacy && item.disabled">{{ item.display_name || item.label }}{{ !legacy && item.disabled ? ' (disabled)' : '' }}</option>
                        </select>
                      </AcornSelect>
                    </div>
                    <AcornText v-if="!items.length && !canCreate(index)" size="sm"><p>No visible choices.</p></AcornText>
                    <AcornButton v-if="canCreate(index)" size="sm" variant="secondary"><button type="button" aria-haspopup="dialog" :disabled="busy"
                      @click="openScopeCreation(index, $event.currentTarget as HTMLButtonElement)">Add {{ fields[index].label.toLowerCase() }}</button></AcornButton>
                    <AcornButton v-if="canRename(index)" size="sm" variant="secondary"><button type="button" aria-haspopup="dialog" :disabled="busy"
                      @click="openScopeCreation(index, $event.currentTarget as HTMLButtonElement, selected[index])">Rename {{ fields[index].label.toLowerCase() }}</button></AcornButton>
                  </AcornStack>
                </section>
              </div>
              <LoadingStatus v-if="pending === 'children'" message="Loading child scopes…" />

              <section v-if="target" :aria-labelledby="`${id}-access`">
                <AcornStack>
                  <AcornHeading size="sm"><h2 :id="`${id}-access`">Access to {{ target.display_name || target.label }}</h2></AcornHeading>
                  <form class="scope-field" @submit.prevent="lookupUser">
                    <label :for="`${id}-subject`">{{ legacy ? 'Auth0 user ID (required)' : 'Sign-in ID (required)' }}</label>
                    <AcornInput size="sm"><input :id="`${id}-subject`" v-model="subject" :aria-describedby="`${id}-subject-help`" maxlength="255" required :disabled="busy" autocomplete="off" @input="clearLookup"></AcornInput>
                    <AcornText size="sm" tone="secondary"><p :id="`${id}-subject-help`">{{ legacy ? 'Use the Auth0 user ID of an existing member of this tenant.' : 'Copy the user ID from the member’s profile in your identity provider.' }}</p></AcornText>
                    <AcornButton v-if="canList" size="sm" variant="secondary" :loading="pending === 'lookup'"><button type="submit" :disabled="busy || !subjectValid">Check access</button></AcornButton>
                  </form>
                  <div v-if="legacy && checkedSubject" class="scope-field">
                    <AcornText size="sm"><p>{{ currentGrant ? 'Direct access granted.' : 'No direct assignment.' }}<template v-if="inheritedFrom"> Access is inherited from {{ inheritedFrom }}.</template></p></AcornText>
                    <AcornButton size="sm" variant="primary" :loading="pending === 'grant' || pending === 'revoke'"><button type="button" :disabled="busy" @click="changeAccess(!currentGrant)">{{ currentGrant ? 'Revoke access' : 'Grant access' }}</button></AcornButton>
                  </div>
                  <template v-if="!legacy">
                    <AcornText v-if="pendingAccess.has(accessKey)" role="alert" size="sm"><p>{{ pendingAccess.get(accessKey) }}</p></AcornText>
                    <AcornText v-if="lookup" size="sm" role="status">
                      <p>{{ lookup.direct ? 'Direct access granted.' : 'No direct assignment.' }}</p>
                      <p v-if="inheritedFrom">Access is inherited from {{ inheritedFrom }}.</p>
                      <p v-else-if="!lookup.truncated">No inherited access.</p>
                      <p v-if="lookup.truncated">Only some inherited assignments are shown.</p>
                    </AcornText>
                    <div class="scope-actions">
                      <AcornButton v-if="canChange(false)" size="sm" variant="secondary" :loading="pending === 'revoke'"><button type="button" :disabled="busy" @click="changeManagedAccess(false)">Revoke access</button></AcornButton>
                      <AcornButton v-if="canChange(true)" size="sm" variant="primary" :loading="pending === 'grant'"><button type="button" :disabled="busy" @click="changeManagedAccess(true)">Grant access</button></AcornButton>
                    </div>
                  </template>
                </AcornStack>
              </section>
            </template>
          </AcornStack>
        </AcornMainContent>
      </template>
    </AcornMainWorkArea>
  </main>
  <CreateDialog v-if="scopeCreation" open :title="(scopeCreation.rename ? 'Rename ' : 'Add ') + fields[scopeCreation.index].label.toLowerCase()"
    :form-id="`${id}-create-scope`" :submit-label="(scopeCreation.rename ? 'Rename ' : 'Create ') + fields[scopeCreation.index].label.toLowerCase()"
    :busy="busy" :submit-disabled="!scopeDraftName.trim() || Boolean(pendingScope)" :initial-focus="scopeName"
    :return-focus="scopeCreation.source" @close="finishScopeCreation()">
    <AcornStack>
      <AcornForm layout="vertical"><form :id="`${id}-create-scope`" @submit.prevent="addScope">
        <AcornInput><AcornFormField :label="fields[scopeCreation.index].label + ' name (required)'">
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
