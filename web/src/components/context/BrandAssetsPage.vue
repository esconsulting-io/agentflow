<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from "vue";
import { AcornBadge, AcornButton, AcornForm, AcornFormField, AcornInformationList, AcornInlineAlert, AcornInput, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../AcornTypography";
import LoadingStatus from "../LoadingStatus.vue";
import SettingsSection from "../settings/SettingsSection.vue";
import UnsavedChangesFooter from "../settings/UnsavedChangesFooter.vue";
import { holdStartupWhile } from "../../composables/startup-readiness";
import { brandAssetUrl, createBrandAssets, type BrandAssetField, type BrandAssetsRepository } from "../../lib/brand-assets";

const props = defineProps<{ repository: BrandAssetsRepository; externalBlocked?: boolean }>();
const emit = defineEmits<{ "website-saved": [website: string | null] }>();
const revision = ref(0);
const controller = createBrandAssets(props.repository, () => revision.value++);
const state = computed(() => { void revision.value; return { ...controller.state, draft: { ...controller.state.draft } }; });
const dirty = computed(() => { void revision.value; return controller.dirty; });
const busy = computed(() => { void revision.value; return controller.busy; });
const blocked = computed(() => { void revision.value; return controller.contextBlocked; });
const phase = computed(() => state.value.phase);
const disabled = computed(() => busy.value || ["uncertain", "forbidden", "retired"].includes(phase.value));
const saveLabel = computed(() => phase.value === "conflict" ? "Use my edits" : phase.value === "error" ? "Retry saving assets" : "Save assets");
const fields: { key: BrandAssetField; label: string; placeholder: string }[] = [
  { key: "website_url", label: "Website URL", placeholder: "https://example.com" },
  { key: "favicon_url", label: "Favicon URL", placeholder: "https://example.com/favicon.ico" },
  { key: "logo_url", label: "Logo URL", placeholder: "https://example.com/logo.svg" },
  { key: "icon_url", label: "Icon URL", placeholder: "https://example.com/icon.svg" },
];
const errors = computed(() => Object.fromEntries(fields.flatMap(({ key }) =>
  brandAssetUrl(state.value.draft[key]) ? [] : [[key, "Enter an absolute http:// or https:// URL, or leave the field empty."]]
)));
const invalid = computed(() => Object.keys(errors.value).length > 0);
const form = ref<HTMLFormElement | null>(null);
const focusHeading = () => form.value?.querySelector<HTMLElement>("#brand-assets-heading")?.focus({ preventScroll: true });
const edit = (key: BrandAssetField, event: Event) => controller.edit(key, (event.target as HTMLInputElement).value);

function publishWebsite() {
  if (phase.value === "ready" && state.value.baseline) emit("website-saved", state.value.baseline.website_url);
}
async function save() {
  if (props.externalBlocked || disabled.value || !dirty.value || invalid.value) return;
  await controller.save();
  publishWebsite();
  await nextTick();
  if (phase.value !== "retired" && document.activeElement === document.body) focusHeading();
}
async function check() {
  await controller.check();
  publishWebsite();
}
const load = () => controller.load();
const clear = () => controller.discardLocal();

onMounted(() => { void load(); });
onBeforeUnmount(() => controller.retire());
defineExpose({ requiresLeaveGuard: computed(() => dirty.value || blocked.value), contextBlocked: blocked, busy, phase, discardLocal: clear, retire: () => controller.retire() });
holdStartupWhile(() => phase.value === "loading");
</script>

<template>
  <AcornForm layout="horizontal" control-size="md" control-width="full" class="settings-editor-form brand-assets-form">
    <form id="brand-assets-form" ref="form" aria-label="Website and logos" @submit.prevent="save">
      <SettingsSection variant="card" title="Website and logos" :heading-level="3" heading-id="brand-assets-heading" :heading-tab-index="-1">
        <AcornStack>
          <div><AcornBadge size="sm">Tenant-wide</AcornBadge></div>
          <LoadingStatus v-if="phase === 'loading'" message="Loading brand assets…" />
          <template v-if="state.baseline">
            <div data-acorn-settings-rows>
              <AcornInput v-for="field in fields" :key="field.key">
                <AcornFormField
                  :label="field.label"
                  :error-message="errors[field.key]"
                  :help-text="!disabled && state.baseline[field.key] && !state.draft[field.key].trim() ? 'Cleared when saved.' : undefined"
                >
                  <input type="text" inputmode="url" :placeholder="field.placeholder" :value="state.draft[field.key]" :disabled="disabled" :aria-invalid="errors[field.key] ? 'true' : undefined" autocomplete="off" @input="edit(field.key, $event)" />
                </AcornFormField>
              </AcornInput>
            </div>
          </template>
          <AcornText v-if="phase === 'ready' && state.message" role="status"><p>{{ state.message }}</p></AcornText>
          <AcornInlineAlert v-else-if="state.message" :tone="phase === 'conflict' || phase === 'uncertain' ? 'warning' : 'critical'" announcement="assertive">
            <div data-acorn-inline-alert-message>{{ state.message }}</div>
            <div v-if="phase === 'uncertain' || phase === 'error' && !state.baseline" data-acorn-inline-alert-actions>
              <AcornButton v-if="phase === 'uncertain'" variant="secondary" size="sm"><button type="button" :disabled="busy" @click="check">Check saved state</button></AcornButton>
              <AcornButton v-else variant="secondary" size="sm"><button type="button" @click="load">Retry loading brand assets</button></AcornButton>
            </div>
          </AcornInlineAlert>
          <AcornStack v-if="state.baseline && (phase === 'conflict' || phase === 'uncertain')">
            <AcornHeading size="sm"><h4>Last checked saved assets</h4></AcornHeading>
            <AcornInformationList><dl aria-label="Last checked saved assets">
              <div v-for="field in fields" :key="field.key"><dt>{{ field.label }}</dt><dd>{{ state.baseline[field.key] || 'Empty' }}</dd></div>
            </dl></AcornInformationList>
          </AcornStack>
          <UnsavedChangesFooter :visible="dirty" status-text="Unsaved asset edits." form="brand-assets-form" :busy="phase === 'saving'" :disabled="disabled || Boolean(externalBlocked) || invalid" :clear-disabled="disabled || Boolean(externalBlocked)" :hide-save="phase === 'uncertain' || phase === 'forbidden'" :save-label="saveLabel" :clear-label="phase === 'conflict' ? 'Reload saved values' : 'Clear asset edits'" :return-focus="focusHeading" @clear="clear" />
        </AcornStack>
      </SettingsSection>
    </form>
  </AcornForm>
</template>

<style scoped>
.brand-assets-form { --app-settings-field-columns: minmax(0, 1fr) minmax(0, 40%); }
</style>
