<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, useId } from "vue";
import { AcornBadge, AcornButton, AcornForm, AcornInlineAlert, AcornMenu, AcornMenuItem, AcornStack, AcornTooltip } from "@esconsulting-io/acorn-ui-vue";
import type { MenuSelectDetail } from "@esconsulting-io/acorn-ui-vue";
import AppIcon from "../AppIcon.vue";
import { AcornHeading, AcornText } from "../AcornTypography";
import LoadingStatus from "../LoadingStatus.vue";
import SettingsSection from "../settings/SettingsSection.vue";
import UnsavedChangesFooter from "../settings/UnsavedChangesFooter.vue";
import BrandProfileField from "./BrandProfileField.vue";
import { holdStartupWhile } from "../../composables/startup-readiness";
import { createBrandProfile, type BrandProfileReplacement, type BrandProfileRepository } from "../../lib/brand-profile";
import { brandProfileFields, brandProfileSchema, type BrandProfileField as ProfileKey } from "../../lib/brand-profile-schema";

const props = defineProps<{ repository: BrandProfileRepository; externalBlocked?: boolean }>();
const emit = defineEmits<{ "replace-request": [kind: BrandProfileReplacement, source: HTMLButtonElement] }>();
const revision = ref(0);
const paletteRevision = ref(0);
const replaceTrigger = ref<HTMLButtonElement | null>(null);
const regenerateReasonId = useId();
const form = ref<HTMLFormElement | null>(null);
const controller = createBrandProfile(props.repository, () => revision.value++);
const state = computed(() => { void revision.value; return { ...controller.state, draft: controller.state.draft ? { ...controller.state.draft } : null }; });
const dirty = computed(() => { void revision.value; return controller.dirty; });
const busy = computed(() => { void revision.value; return controller.busy; });
const blocked = computed(() => { void revision.value; return controller.contextBlocked; });
const errors = computed(() => { void revision.value; return controller.errors; });
const phase = computed(() => state.value.phase);
const unavailable = computed(() => busy.value || ["uncertain", "forbidden", "retired"].includes(phase.value));
const replacementBlockedReason = computed(() => {
  if (phase.value === 'uncertain') return 'Check the saved profile before replacing it.';
  if (phase.value === 'forbidden') return 'Brand changes require branding write or tenant administrator permission.';
  if (phase.value === 'retired') return 'Reopen Brand to replace the profile.';
  if (busy.value) return 'Wait for the current profile operation to finish.';
  return props.externalBlocked ? 'Review Website and logos before replacing the profile.' : '';
});
const disabled = computed(() => Boolean(replacementBlockedReason.value));
const regenerateReason = computed(() => {
  const baseline = state.value.baseline;
  if (!baseline?.websiteKnown) return 'Reload the profile to verify the saved website.';
  return baseline.website ? '' : 'Save a website URL in Website and logos first.';
});
function requestReplacement({ detail }: CustomEvent<MenuSelectDetail>) {
  const source = replaceTrigger.value;
  if (disabled.value || !source) return;
  if (detail.value === 'reset' || (detail.value === 'regenerate' && !regenerateReason.value)) {
    emit('replace-request', detail.value, source);
  }
}
const node = (key: ProfileKey) => brandProfileSchema.fields![key]!;
const identity = ["company_name", "overview"] as const;
const palette: readonly ProfileKey[] = ["colors", "color_blends", "color_usage_rules"];
const groups: { title: string; fields: readonly ProfileKey[] }[] = [
  { title: "Color palette", fields: palette },
  { title: "Typography and hierarchy", fields: ["typography", "hierarchy"] },
  { title: "Links and imagery", fields: ["social_links", "company_links", "hero_image_url"] },
  { title: "Design tokens", fields: ["design_tokens"] },
];
const pendingLabels = { save: "Saving profile…", regenerate: "Regenerating profile…", reset: "Resetting profile…" };
const status = computed(() => {
  if (phase.value === "saving" && state.value.writeKind) return pendingLabels[state.value.writeKind];
  return phase.value === "ready" && !dirty.value ? state.value.message : "";
});
const error = computed(() => phase.value !== "ready" && state.value.message
  ? state.value.message
  : errors.value.length ? "Complete the highlighted profile fields before saving." : "");
const saveLabel = computed(() => phase.value === "conflict" ? "Use my profile edits" : phase.value === "error" ? "Retry saving profile" : "Save profile");
const focusHeading = () => form.value?.querySelector<HTMLElement>("#brand-profile-heading")?.focus({ preventScroll: true });

async function focusAfter(action: () => Promise<void>) {
  await action();
  await nextTick();
  if (phase.value !== "retired" && document.activeElement === document.body) focusHeading();
}
function save() {
  if (!disabled.value && dirty.value && !errors.value.length) return focusAfter(() => controller.save());
}
const load = () => focusAfter(() => controller.load());
const check = () => focusAfter(() => controller.check());
const adopt = () => focusAfter(() => controller.adoptCurrent());
function clear() {
  controller.discardLocal();
  paletteRevision.value++;
}
const replace = (kind: BrandProfileReplacement) => disabled.value ? Promise.resolve() : focusAfter(() => controller.replace(kind));
function date(value: string | null) {
  if (!value) return "Update time unavailable";
  const qualified = /Z$|[+-]\d\d:\d\d$/.test(value) ? value : value + "Z";
  return "Updated " + new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" }).format(new Date(qualified));
}

onMounted(() => { void controller.load(); });
onBeforeUnmount(() => controller.retire());
defineExpose({
  busy, contextBlocked: blocked, phase, document: computed(() => state.value.baseline),
  requiresLeaveGuard: computed(() => dirty.value || blocked.value), discardLocal: clear, retire: () => controller.retire(),
  replace, setSavedWebsite: controller.setSavedWebsite,
});
holdStartupWhile(() => phase.value === "loading");
</script>

<template>
  <AcornForm layout="horizontal" control-size="md" class="settings-editor-form">
    <form data-acorn-settings-widths id="brand-profile-form" ref="form" aria-label="Brand profile" @submit.prevent="save">
      <div class="brand-profile-sections">
        <SettingsSection variant="card" title="Brand profile" :heading-level="3" heading-id="brand-profile-heading" :heading-tab-index="-1">
          <AcornStack>
            <LoadingStatus v-if="phase === 'loading'" message="Loading brand profile…" />
            <template v-if="state.baseline && state.draft">
              <div class="brand-profile-summary">
                <AcornBadge size="sm">Tenant-wide</AcornBadge>
                <AcornText size="sm" tone="secondary"><p>{{ date(state.baseline.version) }}</p></AcornText>
              </div>
              <AcornText v-if="!state.baseline.websiteKnown" size="sm"><p>The saved website could not be verified. Reload this profile before regenerating.</p></AcornText>
              <AcornText v-else-if="!state.baseline.website" size="sm"><p>Save a website URL in Website and logos before regenerating.</p></AcornText>
              <div class="brand-profile-actions">
                <AcornButton v-if="!state.baseline.websiteKnown" variant="secondary" size="sm"><button type="button" :disabled="unavailable" @click="load">{{ dirty ? "Discard profile edits and reload" : "Reload profile" }}</button></AcornButton>
                <AcornMenu label="Replace profile" placement="bottom-start" @menu-select="requestReplacement">
                 <AcornTooltip>
                  <AcornButton variant="secondary" size="sm">
                   <button ref="replaceTrigger" type="button" data-acorn-menu-trigger :aria-disabled="disabled ? 'true' : undefined">
                    Replace profile<AppIcon name="action.dropdown" data-acorn-button-icon="end" />
                   </button>
                  </AcornButton>
                  <template #content><span>{{ replacementBlockedReason }}</span></template>
                 </AcornTooltip>
                 <div data-acorn-menu-content hidden>
                  <AcornMenuItem value="regenerate" aria-label="Regenerate from website" :disabled="Boolean(regenerateReason)"
                   :aria-describedby="regenerateReason ? regenerateReasonId : undefined">
                   <AppIcon name="action.regenerate" />
                   <span data-acorn-row-copy>
                    <span data-acorn-row-label>Regenerate from website</span>
                    <span v-if="regenerateReason" :id="regenerateReasonId" data-acorn-row-reason>{{ regenerateReason }}</span>
                   </span>
                  </AcornMenuItem>
                  <AcornMenuItem value="reset" destructive>
                   <AppIcon name="action.reset" /><span>Reset to defaults</span>
                  </AcornMenuItem>
                 </div>
                </AcornMenu>
              </div>
              <div data-acorn-settings-rows>
                <BrandProfileField v-for="key in identity" :key="key" :node="node(key)" :path="node(key).label" :value="state.draft[key]" :disabled="disabled" @change="controller.edit(key, $event)" />
              </div>
            </template>
            <AcornText v-if="status" size="sm" :tone="phase === 'saving' ? 'secondary' : undefined" :class="{ 'sr-only': phase === 'ready' }" role="status"><p>{{ status }}</p></AcornText>
            <AcornInlineAlert v-if="error" :tone="phase === 'conflict' || phase === 'uncertain' ? 'warning' : 'critical'" announcement="assertive">
              <div data-acorn-inline-alert-message>{{ error }}</div>
              <div v-if="phase === 'uncertain' || phase === 'error' && !state.baseline" data-acorn-inline-alert-actions>
                <AcornButton v-if="phase === 'error'" variant="secondary" size="sm"><button type="button" :disabled="busy" @click="load">Retry loading brand profile</button></AcornButton>
                <AcornButton v-else variant="secondary" size="sm"><button type="button" :disabled="busy" @click="check">Check saved profile</button></AcornButton>
              </div>
            </AcornInlineAlert>
          </AcornStack>
        </SettingsSection>

        <template v-if="state.draft">
          <SettingsSection v-for="group in groups" :key="group.title" variant="card" :title="group.title" :heading-level="4">
            <div data-acorn-settings-rows>
              <BrandProfileField v-for="key in group.fields" :key="palette.includes(key) ? key + ':' + paletteRevision : key" :node="node(key)" :path="node(key).label" :value="state.draft[key]" :disabled="disabled" :depth="5" :show-heading="key !== 'design_tokens'" :list-items="palette.includes(key)" @change="controller.edit(key, $event)" />
            </div>
          </SettingsSection>
        </template>

        <SettingsSection v-if="state.current" variant="card" :title="state.current.version === null ? 'Current profile' : 'Current saved profile'" :heading-level="4">
          <AcornStack>
            <AcornText size="sm" tone="secondary"><p>{{ date(state.current.version) }}</p></AcornText>
            <BrandProfileField v-for="key in brandProfileFields" :key="key" :node="node(key)" :path="'Current ' + node(key).label" :value="state.current.values[key]" :disabled="true" :depth="5" :list-items="palette.includes(key)" read-only />
            <AcornButton v-if="phase === 'uncertain' && state.checked" variant="secondary" size="sm"><button type="button" :disabled="busy" @click="adopt">{{ state.current.version === null ? 'Use current profile' : 'Use current saved profile' }}</button></AcornButton>
          </AcornStack>
        </SettingsSection>

        <UnsavedChangesFooter :visible="dirty" status-text="Unsaved profile edits." form="brand-profile-form" :busy="phase === 'saving'" :disabled="disabled || Boolean(errors.length)" :clear-disabled="disabled" :hide-save="phase === 'uncertain' || phase === 'forbidden'" :save-label="saveLabel" clear-label="Clear profile edits" :return-focus="focusHeading" @clear="clear" />
      </div>
    </form>
  </AcornForm>
</template>

<style scoped>
.brand-profile-sections { display: grid; gap: var(--acorn-space-2xl); }
.brand-profile-actions, .brand-profile-summary { display: flex; flex-wrap: wrap; align-items: center; gap: var(--acorn-space-sm); }
</style>
