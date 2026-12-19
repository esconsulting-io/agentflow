<script setup lang="ts">
import { computed, markRaw, nextTick, onScopeDispose, reactive, ref, shallowReactive, shallowRef, watch } from "vue";
import type { ResponseFormat } from "../../../lib/responses/models.ts";
import { AcornBox, AcornButton, AcornButtonGroup, AcornCodeViewer, AcornConfigurationForm, AcornConfirmationDialog, AcornDialog, AcornForm, AcornFormField, AcornInlineAlert, AcornInput, AcornRadio, AcornRadioGroup, AcornStack, AcornSurfaceHeader, AcornTextArea } from "@esconsulting-io/acorn-ui-vue";
import type { AcornConfigurationFormRef, ConfigurationChangeDetail, ConfigurationFormConfiguration, ConfirmationDialogActionDetail, DialogOpenChangeDetail } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import SettingsSection from "../../settings/SettingsSection.vue";
import { configurationActionIcon } from "../../../lib/icons";
import { NestedEditorConflictError } from "../../../lib/agents/draft";
import type { NestedEditor } from "../../../lib/agents/draft";
import { applyResponseEditor, backNeedsReset, definedFieldNames, editorFingerprint, jsonUnavailableReason, needsSummary, openResponseEditor, resetToBuilder, responseEditorErrors, responseFormatSlice, returnToBuilder, showJsonEditor, showPreview, summarizeResponseFormat, validJsonFormat } from "../../../lib/agents/response-format";
import type { ResponseEditorErrors, ResponseEditorState, SchemaField } from "../../../lib/agents/response-format";
import { useAgentScene, useSessionSnapshot } from "../scene-context";
import P03ResponseFields from "./P03ResponseFields.vue";

const props = defineProps<{ region: "detail-config" | "overlays" }>();
const scene = useAgentScene(), edit = useSessionSnapshot(scene.edit);
/** The open editor, shared by the section that opens it and the overlays mount that renders it. */
const store = scene.state("p03.editor", () => reactive({
  open: false,
  inspection: null as string | null,
  state: null as ResponseEditorState | null,
  /** The session's nested editor: it holds the copy of the parent draft and applies into it. */
  parent: null as NestedEditor<ResponseFormat | null> | null,
  /** The editor as it opened, to tell unapplied work from an untouched editor. */
  opened: "",
  /** What the last refused Apply found. Kept current while the user fixes it. */
  errors: null as ResponseEditorErrors | null,
  /** The summary alert of a refused Apply. The next edit hides it; the marks on the fields stay until fixed. */
  alert: false,
  /** Fields shown as one-line rows. */
  collapsed: new Set<string>(),
  confirm: null as "edit" | "reset" | null,
  returnFocus: null as HTMLElement | null,
  /** Where focus goes when the editor opens: the chosen Format. */
  initialFocus: null as HTMLElement | null,
}));

// ---- The setting ---------------------------------------------------------------------------------
const slice = computed(() => edit.value.slices[responseFormatSlice]);
const shown = computed(() => slice.value?.status === "ready");
const editable = computed(() => scene.workspace.canEdit.value);
const format = computed<ResponseFormat | null>(() => slice.value?.[editable.value ? "draft" : "baseline"] ?? null);
const saved = computed(() => (slice.value?.baseline ?? null) !== null);
const busy = computed(() => scene.workspace.busy.value || edit.value.busy);
function beginSettingEdit() {
  return editable.value && !busy.value && scene.beginConfigEditing();
}
/** "Off", "Valid JSON", or the defined fields by name. */
function formatSummary(value: ResponseFormat | null) {
  const names = definedFieldNames(value), text = summarizeResponseFormat(value);
  if (!names.length) return text;
  const listed = names.slice(0, 6).join(", ");
  return `${text}: ${listed}${names.length > 6 ? ` and ${names.length - 6} more` : ""}`;
}
const retainedFormat = scene.state("p03.retainedFormat", () => shallowReactive({ format: null as ResponseFormat | null }));
const enabledKey = "p03.enabled";
const settingForm = ref<AcornConfigurationFormRef | null>(null);
function settingConfiguration(): ConfigurationFormConfiguration {
  return {
    fields: [{
      key: enabledKey,
      kind: "boolean",
      label: "Require JSON responses",
      helpText: "Replies are JSON: any valid object, or only the fields you define.",
      configurationAction: { label: "Edit response format", viewLabel: "View response format", icon: configurationActionIcon, onOpen: openEditor },
    }],
    values: { [enabledKey]: format.value !== null },
    defaults: { [enabledKey]: saved.value },
  };
}
const configuration = shallowRef(settingConfiguration());
// Rebuilt when the saved value arrives or changes, never for a draft change: the control is not replaced under the user.
watch([shown, saved], () => { configuration.value = settingConfiguration(); });
watch(() => format.value !== null, on => { const element = settingForm.value?.element;if (element && element.values[enabledKey] !== on) element.acceptValues({ [enabledKey]: on }); });
function changed(detail: ConfigurationChangeDetail) {
  const on = detail.values[enabledKey] === true;
  const current = format.value;
  if (on === (current !== null) || !beginSettingEdit()) return;
  const previous = retainedFormat.value.format;
  retainedFormat.value.format = on ? null : current;
  scene.edit.value.change(responseFormatSlice, on ? previous ?? { ...validJsonFormat } : null);
}
const collapseAll = (fields: readonly SchemaField[], into: Set<string>) => { for (const field of fields) { into.add(field.id);collapseAll(field.children, into); } };
function openEditor(event: Event) {
  const current = format.value;
  if (!current || busy.value) return;
  const state = store.value;
  if (!editable.value) {
    state.inspection = formatSummary(current);
    state.initialFocus = null;
    state.returnFocus = event.currentTarget as HTMLElement;
    state.open = true;
    return;
  }
  if (!beginSettingEdit()) return;
  const parent = scene.edit.value.nested(responseFormatSlice);
  const opened = openResponseEditor(parent.start());
  state.state = opened;state.opened = editorFingerprint(opened);
  state.errors = null;state.alert = false;
  // A saved schema opens as rows to scan; a field is opened to change it.
  state.collapsed = new Set();collapseAll(opened.fields, state.collapsed);
  state.parent = markRaw(parent);state.confirm = null;state.returnFocus = event.currentTarget as HTMLElement;
  // The editor's form is rendered first, so the dialog can open with focus on the chosen Format.
  void nextTick(() => { if (!state.state || !state.parent) return;state.initialFocus = document.querySelector<HTMLElement>("#p03-editor input[name='p03-format']:checked");state.open = true; });
}

// ---- The editor (overlays) -----------------------------------------------------------------------
const editor = computed(() => store.value.state);
const errors = computed(() => store.value.errors);
const jsonReason = computed(() => editor.value ? jsonUnavailableReason(editor.value) : null);
/** Said once: beside the buttons until Apply has marked the fields, then only that the marked fields need fixing. */
const jsonReasonText = computed(() => errors.value?.fields.length ? "Fix the highlighted fields to view or edit the JSON." : `${jsonReason.value} Then you can view or edit the JSON.`);
const anyOpen = computed(() => { const fields = editor.value?.fields ?? [];return fields.some(field => !store.value.collapsed.has(field.id)); });
const dirty = () => { const state = store.value;return state.open && state.state !== null && editorFingerprint(state.state) !== state.opened; };
const dialogElement = ref<HTMLElement | null>(null), alertElement = ref<HTMLElement | null>(null);
function close() { const state = store.value;state.parent?.cancel();state.open = false;state.inspection = null;state.confirm = null;state.parent = null;state.state = null;state.errors = null;state.alert = false; }
/** Any edit hides the summary; marks on fields stay current until each is fixed. */
function edited() {
  const state = store.value;
  if (!state.state) return;
  state.state.error = null;state.alert = false;
  if (state.errors) state.errors = responseEditorErrors(state.state);
}
function refuse(found: ResponseEditorErrors) {
  const state = store.value;
  state.errors = found;state.alert = true;
  // A problem in a closed field opens it and every field it is nested in.
  for (const item of found.fields) for (const id of [...item.ancestors, ...(item.fieldId ? [item.fieldId] : [])]) state.collapsed.delete(id);
  void nextTick(() => {
    const invalid = dialogElement.value?.querySelector<HTMLElement>("[aria-invalid='true']");
    if (invalid) { invalid.scrollIntoView({ block: "center" });(invalid.closest("acorn-select")?.querySelector<HTMLElement>("[role='combobox']") ?? invalid).focus({ preventScroll: true }); }
    else alertElement.value?.scrollIntoView({ block: "nearest" });
  });
}
function apply() {
  const state = store.value;
  if (!state.state || !state.parent) return;
  if (!scene.workspace.canEdit.value) { close();return; }
  const result = applyResponseEditor(state.state);
  if ("errors" in result) { refuse(result.errors);return; }
  try { state.parent.set(result.format);state.parent.apply(); }
  catch (error) {
    // The Config draft changed under the open editor: keep the editor so nothing typed is lost.
    if (error instanceof NestedEditorConflictError) { refuse({ summary: "The response format changed while this editor was open. Cancel and open it again.", fields: [] });return; }
    throw error;
  }
  state.parent = null;close();
}
/** Cancel, Escape and the dialog's own dismissal are one request: drop the editor's changes. */
function dialogChange(event: CustomEvent<DialogOpenChangeDetail>) { if (event.target === event.currentTarget && !event.detail.open) close(); }
function setMode(mode: ResponseEditorState["mode"]) { if (editor.value) { editor.value.mode = mode;edited(); } }
function viewJson() { if (editor.value) showPreview(editor.value); }
function askEditJson() { if (editor.value) store.value.confirm = "edit"; }
function backToBuilder() {
  if (!editor.value) return;
  if (backNeedsReset(editor.value)) store.value.confirm = "reset";else { returnToBuilder(editor.value);edited(); }
}
function confirmed(event: CustomEvent<ConfirmationDialogActionDetail>) {
  if (event.target !== event.currentTarget) return;
  const state = store.value, asked = state.confirm;
  state.confirm = null;
  if (event.detail.action !== "confirm" || !state.state) return;
  if (asked === "edit") showJsonEditor(state.state);else if (asked === "reset") { resetToBuilder(state.state);state.collapsed = new Set(); }
  state.errors = null;state.alert = false;
}
function jsonInput(event: Event) { if (editor.value) { editor.value.text = (event.target as HTMLTextAreaElement).value;edited(); } }
function toggleAll() { const state = store.value;if (anyOpen.value) collapseAll(state.state?.fields ?? [], state.collapsed);else state.collapsed = new Set(); }
if (props.region === "overlays") {
  const forgetRetainedFormat = () => { retainedFormat.value.format = null; };
  watch([() => edit.value.agentId, () => scene.workspace.configResetVersion.value], forgetRetainedFormat);
  watch(() => edit.value.editing, editing => { if (!editing) forgetRetainedFormat(); });
  watch(() => slice.value?.baseline != null, hasFormat => { if (!hasFormat) forgetRetainedFormat(); });
  watch(() => edit.value.lastOutcome, outcome => {
    if (outcome?.status === "confirmed" && outcome.value.includes("config")) forgetRetainedFormat();
  });
  // The sessions close a nested editor when its agent or draft goes away; the dialog follows.
  watch(edit, () => { const state = store.value;if (state.open && state.parent && !state.parent.open) { state.parent = null;close(); } });
  // The editor belongs to the Config page it was opened from: another section, agent or page closes it.
  watch([() => scene.workspace.route.value.kind, () => scene.workspace.route.value.section, () => scene.workspace.route.value.agentId], () => { if (store.value.open) close(); });
  // Unapplied editor work is asked about before any navigation that would drop it. It cannot be
  // saved from the leave dialog (Apply is the editor's own step), so the choice is discard or stay.
  onScopeDispose(scene.workspace.registerLeaveGuard({ label: "the response format editor", blocks: () => dirty(), discard: close }));
}
</script>

<template>
  <section v-if="region === 'detail-config' && shown" aria-label="Response format">
    <SettingsSection variant="card" heading-size="lg" heading-id="p03-heading-edit" title="Response format">
      <div>
        <div>
          <fieldset :disabled="busy" class="agent-form-fields">
            <div data-acorn-settings-rows>
              <AcornConfigurationForm ref="settingForm" :configuration="configuration" :mode="editable ? 'edit' : 'display'" layout="sectioned" @configuration-change="changed" />
            </div>
          </fieldset>
        </div>
      </div>
    </SettingsSection>
  </section>

  <template v-else-if="region === 'overlays'">
    <AcornDialog :open="store.open" controlled :initial-focus-element="store.initialFocus" :final-focus-element="store.returnFocus" @dialog-open-change="dialogChange">
      <section ref="dialogElement" data-acorn-dialog-content class="agents-dialog">
        <header><AcornSurfaceHeader><AcornHeading size="sm" slot="heading"><h2 data-acorn-dialog-title>Response format</h2></AcornHeading></AcornSurfaceHeader></header>
        <div data-acorn-dialog-body>
          <AcornBox v-if="store.inspection !== null">
            <AcornText size="sm"><p data-acorn-dialog-description>{{ store.inspection }}</p></AcornText>
          </AcornBox>
          <AcornBox v-else-if="editor">
            <AcornForm layout="vertical" control-size="sm">
              <form id="p03-editor" @submit.prevent>
                <AcornStack>
                  <AcornText size="sm" tone="secondary"><p data-acorn-dialog-description>Apply updates this agent’s draft. Save config to keep it.</p></AcornText>
                  <AcornRadioGroup>
                    <fieldset aria-describedby="p03-format-help">
                      <legend><AcornText size="sm"><span>Format</span></AcornText></legend>
                      <div data-acorn-radio-options>
                        <AcornRadio><label><input type="radio" name="p03-format" value="json_object" :checked="editor.mode === 'json_object'" @change="setMode('json_object')"><span>Valid JSON</span></label></AcornRadio>
                        <AcornRadio><label><input type="radio" name="p03-format" value="json_schema" :checked="editor.mode === 'json_schema'" @change="setMode('json_schema')"><span>Defined fields</span></label></AcornRadio>
                      </div>
                    </fieldset>
                  </AcornRadioGroup>
                  <AcornText size="sm" tone="secondary"><p id="p03-format-help">{{ editor.mode === 'json_object' ? 'The agent replies with any valid JSON object.' : 'The agent replies with exactly the fields you define.' }}</p></AcornText>

                  <template v-if="editor.mode === 'json_schema'">
                    <AcornInput><AcornFormField label="Schema name" help-text="Up to 64 letters, numbers, hyphens or underscores. Blank uses agent_response." :error-message="errors?.name ?? ''">
                      <input id="p03-schema-name" type="text" autocomplete="off" spellcheck="false" :aria-invalid="errors?.name ? 'true' : undefined" :value="editor.name" @input="editor.name = ($event.target as HTMLInputElement).value;edited()">
                    </AcornFormField></AcornInput>

                    <AcornButtonGroup treatment="spaced" size="sm" gap="xs">
                      <AcornButton v-if="editor.view === 'fields'" variant="secondary" size="sm"><button type="button" :disabled="jsonReason !== null" :aria-describedby="jsonReason ? 'p03-json-reason' : undefined" @click="viewJson">View as JSON</button></AcornButton>
                      <AcornButton v-else variant="secondary" size="sm"><button type="button" @click="backToBuilder">Back to field builder</button></AcornButton>
                      <AcornButton v-if="editor.view !== 'json'" variant="secondary" size="sm"><button type="button" :disabled="jsonReason !== null" :aria-describedby="jsonReason ? 'p03-json-reason' : undefined" @click="askEditJson">Edit JSON</button></AcornButton>
                      <AcornButton v-if="editor.view === 'fields' && editor.fields.length" variant="ghost" size="sm"><button type="button" @click="toggleAll">{{ anyOpen ? 'Collapse all fields' : 'Expand all fields' }}</button></AcornButton>
                    </AcornButtonGroup>
                    <AcornText v-if="jsonReason" size="sm" tone="secondary"><p id="p03-json-reason">{{ jsonReasonText }}</p></AcornText>

                    <P03ResponseFields v-if="editor.view === 'fields'" :fields="editor.fields" :collapsed="store.collapsed" :problems="errors?.fields ?? []" @edited="edited" />
                    <template v-else-if="editor.view === 'preview'">
                      <AcornText size="sm" tone="secondary"><p>{{ editor.snapshot !== null ? 'Read-only. Viewing the JSON doesn’t change your fields.' : 'Read-only. This schema uses features the field builder can’t show.' }}</p></AcornText>
                      <div role="group" aria-label="Schema JSON preview"><AcornCodeViewer :content="editor.text" language="json" label="Schema JSON" wrap /></div>
                    </template>
                    <AcornTextArea v-else><AcornFormField label="Schema JSON" help-text="A strict JSON Schema: every property is listed in “required”, and objects set “additionalProperties” to false." :error-message="errors?.json ?? ''">
                      <textarea id="p03-schema-json" rows="12" spellcheck="false" autocomplete="off" :aria-invalid="errors?.json ? 'true' : undefined" :value="editor.text" @input="jsonInput" />
                    </AcornFormField></AcornTextArea>
                  </template>

                  <div v-if="store.alert && errors && needsSummary(errors)" ref="alertElement"><AcornInlineAlert tone="critical" announcement="assertive"><div data-acorn-inline-alert-message><AcornText size="sm"><p>{{ errors.summary }}</p></AcornText></div></AcornInlineAlert></div>
                </AcornStack>
              </form>
            </AcornForm>
          </AcornBox>
        </div>
        <footer class="agents-dialog-actions">
          <AcornButton v-if="store.inspection === null" variant="primary" size="sm"><button type="button" @click="apply">Apply</button></AcornButton>
        </footer>
      </section>
    </AcornDialog>

    <AcornConfirmationDialog :open="store.confirm === 'edit'" @confirmation-action="confirmed">
      <section data-acorn-confirmation-dialog-content class="agents-dialog">
        <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Edit JSON directly?</h2></AcornHeading></header>
        <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>JSON edits are separate from the field builder: once you change the JSON, going back to the builder starts it empty. To only read or copy the schema, use View as JSON.</p></AcornText></AcornBox></div>
        <footer class="agents-dialog-actions">
          <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton>
          <AcornButton variant="primary" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Edit JSON directly</button></AcornButton>
        </footer>
      </section>
    </AcornConfirmationDialog>

    <AcornConfirmationDialog :open="store.confirm === 'reset'" @confirmation-action="confirmed">
      <section data-acorn-confirmation-dialog-content class="agents-dialog">
        <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Switch to field builder?</h2></AcornHeading></header>
        <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>This discards the current JSON and starts with an empty field builder. The saved response format changes only after you apply and save.</p></AcornText></AcornBox></div>
        <footer class="agents-dialog-actions">
          <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Keep editing JSON</button></AcornButton>
          <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Reset and switch</button></AcornButton>
        </footer>
      </section>
    </AcornConfirmationDialog>
  </template>

  <slot v-else />
</template>
