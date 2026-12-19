<script setup lang="ts">
import { computed, nextTick, reactive, ref, useId, watch } from "vue";
import { AcornButton, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { AcornItemManagement } from "@esconsulting-io/acorn-ui-vue/item-management";
import type { ItemManagementMove } from "@esconsulting-io/acorn-ui-vue/item-management";
import type { PromptChip } from "../../../lib/responses/prompts.ts";
import { AcornText } from "../../AcornTypography";
import SettingsSection from "../../settings/SettingsSection.vue";
import { blankChip, chipIconLabel, chipLimit, chipsSlice, newAgentStartingPrompts, startingPromptsIssues, startingPromptsValid, withChips, withDefaults } from "../../../lib/agents/chips";
import type { StartingPromptsDraft } from "../../../lib/agents/chips";
import { deepEqual } from "../../../lib/agents/draft";
import { appIcons, type AppIconName } from "../../../lib/icons";
import { useAgentScene, useSessionSnapshot } from "../scene-context";
import AppIcon from "../../AppIcon.vue";
import P05PromptFields from "./P05PromptFields.vue";

/** One row of the editor: a stable identity while rows move, and the text exactly as typed. */
interface Row { key: string; label: string; prompt: string }
interface DefaultUndo { before: StartingPromptsDraft; rows: Row[]; after: StartingPromptsDraft }
interface InlineDraft { key: string; before: StartingPromptsDraft; rows: Row[]; undo: DefaultUndo | null }
const props = defineProps<{ region: "detail-config" | "overlays" }>();
const scene = useAgentScene(), workspace = scene.workspace;
const edit = useSessionSnapshot(scene.edit);
const isSettings = props.region === "detail-config";
/** Shared by every mount of this scene, per workspace scope. */
const ui = scene.state("p05.chips", () => reactive({
  rows: [] as Row[],
  nextKey: 0,
  active: null as InlineDraft | null,
  attempted: false,
  /** The list Use defaults replaced, until the next change. */
  undo: null as DefaultUndo | null,
}));
const id = useId(), root = ref<HTMLElement | null>(null);
const addButton = ref<HTMLButtonElement | null>(null);
const active = computed<InlineDraft | null>({
  get: () => ui.value.active,
  set: value => { ui.value.active = value; },
});

// ---- The draft in each host ----------------------------------------------------------------------
const slice = computed(() => edit.value.slices[chipsSlice]);
const live = computed(() => scene.repository.value.mode === "live");
const loaded = computed(() => slice.value?.status === "ready");
const editable = computed(() => loaded.value && workspace.editing.value && edit.value.editing);
const disabled = computed(() => workspace.busy.value || edit.value.busy);
const value = computed<StartingPromptsDraft>(() => (editable.value ? slice.value?.draft : slice.value?.baseline) ?? newAgentStartingPrompts());
const saved = computed<StartingPromptsDraft>(() => slice.value?.baseline ?? newAgentStartingPrompts());
function store(next: StartingPromptsDraft) {
  if (isSettings && editable.value && !disabled.value) scene.edit.value.change(chipsSlice, next);
}

// ---- Rows: identity and raw text beside the draft's chips ---------------------------------------------
const chips = computed(() => value.value.chips);
const rows = computed(() => ui.value.rows);
const fresh = (list: readonly PromptChip[]): Row[] => list.map(chip => ({ key: `row-${++ui.value.nextKey}`, label: chip.label, prompt: chip.prompt }));
const inStep = (list: readonly Row[], current: readonly PromptChip[]) => list.length === current.length && list.every((row, index) => row.label.trim() === current[index].label && row.prompt.trim() === current[index].prompt);
if (isSettings) {
  // The draft changed under the rows (a read, a discard, another agent): show it as it is.
  watch(chips, current => { if (!inStep(ui.value.rows, current)) ui.value.rows = fresh(current); }, { immediate: true, flush: "sync" });
  // A newly confirmed save, leaving Edit or another agent ends the typed text: the rows show what is saved.
  const reset = () => {
    ui.value.rows = fresh(chips.value);
    ui.value.undo = null;
    active.value = null;
  };
  watch([editable, () => edit.value.agentId], reset, { flush: "sync" });
  watch(() => saved.value, (next, before) => {
    if (!deepEqual(next, before)) reset();
  }, { flush: "sync" });
}
/** Apply an edit to the rows and the draft's chips together. */
function change(nextRows: Row[], nextChips: PromptChip[]) {
  if (!isSettings || !editable.value || disabled.value) return;
  ui.value.rows = nextRows;ui.value.undo = null;
  store(withChips(value.value, nextChips, saved.value));
}
const replaced = <T,>(list: readonly T[], index: number, item: T) => list.map((current, at) => at === index ? item : current);

// ---- What the section says -------------------------------------------------------------------------
const atLimit = computed(() => chips.value.length >= chipLimit);
const own = computed(() => value.value.source === "agent_override");
const sourceLine = computed(() => {
  if (chips.value.length) return own.value ? "Custom prompts for this agent." : "Using the default prompts.";
  if (own.value) return "New chats with this agent show no starting prompts. The default prompts are turned off for this agent.";
  return "New chats with this agent show no starting prompts.";
});
/** Editing a default, or adding to them, is a decision to stop following the defaults: say so before it happens. */
const ownListHint = computed(() => editable.value && !own.value && chips.value.length > 0 ? "Changing a prompt or adding one gives this agent its own list." : "");
const attempted = computed(() => isSettings && ui.value.attempted);
const issues = computed(() => startingPromptsIssues(value.value));
const iconName = (icon: string): AppIconName => Object.hasOwn(appIcons, `chip.${icon}`) ? `chip.${icon}` as AppIconName : "chip.chat";
const demoItems = computed(() => !live.value && isSettings
  ? (workspace.detail.value?.startingPrompts ?? []).map((label, index) => ({ id: `demo-${index}`, label }))
  : []);
const items = computed(() => chips.value.map((chip, index) => ({
  id: rows.value[index]?.key ?? `prompt-${index}`,
  label: chip.label || "New prompt",
  description: chip.prompt,
})));
const undo = computed(() => isSettings && editable.value && ui.value.undo && deepEqual(value.value, ui.value.undo!.after) ? ui.value.undo : null);

const announcement = ref("");
const control = (name: string) => root.value?.querySelector<HTMLElement>(`[data-p05-control="${name}"]`) ?? null;
async function focusFirstUsable(...names: string[]) {
  await nextTick();
  for (const name of names) { const target = control(name);if (target && !(target as HTMLButtonElement).disabled) { target.focus();return; } }
}
function begin(key: string) {
  if (active.value?.key !== key) active.value = { key, before: value.value, rows: rows.value, undo: undo.value || null };
}
function add() {
  if (atLimit.value || active.value || disabled.value) return;
  const row = fresh([blankChip()])[0];
  begin(row.key);
  change([...rows.value, row], [...chips.value, blankChip()]);
}
function cancel(key: string) {
  if (!isSettings || active.value?.key !== key || disabled.value) return;
  const { before, rows: previousRows, undo: previousUndo } = active.value;
  active.value = null;
  ui.value.rows = previousRows;
  const restored = before.source === "default" ? withDefaults(value.value) : before;
  store(JSON.parse(JSON.stringify(restored)) as StartingPromptsDraft);
  ui.value.undo = previousUndo;
}
function apply(key: string) {
  if (active.value?.key === key && !disabled.value) active.value = null;
}
function useDefaults() {
  if (!isSettings || !editable.value || disabled.value) return;
  const before = value.value, kept = rows.value, after = withDefaults(before);
  ui.value.rows = fresh(after.chips);
  store(after);
  ui.value.undo = { before, rows: kept, after };
  announcement.value = "Default prompts restored.";
  void focusFirstUsable("undo", "add");
}
function undoDefaults() {
  const last = undo.value;
  if (!isSettings || !last || disabled.value || active.value) return;
  ui.value.rows = last.rows;ui.value.undo = null;
  // A plain copy: the kept draft has been held in reactive state, and the session stores plain data.
  store(JSON.parse(JSON.stringify(last.before)) as StartingPromptsDraft);
  announcement.value = "Your prompts are back.";
  void focusFirstUsable("defaults", "add");
}
const setText = (index: number, field: "label" | "prompt", typed: string) => change(replaced(rows.value, index, { ...rows.value[index], [field]: typed }), replaced(chips.value, index, { ...chips.value[index], [field]: typed.trim() }));
function setIcon(index: number, icon: PromptChip["icon"]) {
  change(rows.value, replaced(chips.value, index, { ...chips.value[index], icon }));
}
function reorder({ itemId, fromIndex, toIndex }: ItemManagementMove) {
  if (active.value || rows.value[fromIndex]?.key !== itemId || toIndex < 0 || toIndex >= rows.value.length) return;
  const nextRows = [...rows.value], nextChips = [...chips.value];
  nextRows.splice(toIndex, 0, ...nextRows.splice(fromIndex, 1));
  nextChips.splice(toIndex, 0, ...nextChips.splice(fromIndex, 1));
  change(nextRows, nextChips);
}
function remove(key: string) {
  const index = rows.value.findIndex(row => row.key === key);
  if (index < 0 || active.value) return;
  change(rows.value.filter((_, at) => at !== index), chips.value.filter((_, at) => at !== index));
  announcement.value = `Prompt ${index + 1} removed.`;
}

// Not while a save is running: its fields are disabled until the outcome is in.
if (isSettings) watch([attempted, editable, () => edit.value.lastOutcome], ([refused, editing]) => {
  const first = issues.value[0], row = first && rows.value[first.index];
  if (refused && editing && row) begin(row.key);
}, { immediate: true });
if (props.region === "overlays") {
  const editDraft = () => edit.value.slices[chipsSlice]?.draft;
  // A saved agent's refusal is said once, by the page's save alert, whose "Go to" action focuses the field. Here the fields only show what is missing.
  watch(() => edit.value.lastOutcome, outcome => { const draft = editDraft();if (outcome && outcome.status !== "confirmed" && draft && !startingPromptsValid(draft)) ui.value.attempted = true; });
  watch(() => { const draft = editDraft();return !edit.value.editing || !draft || startingPromptsValid(draft); }, settled => { if (settled) ui.value.attempted = false; });

}
</script>

<template>
  <section v-if="isSettings && (loaded || !live)" ref="root" :aria-labelledby="`${id}-heading`" class="p05" data-host="edit">
    <SettingsSection variant="card" :heading-level="3" :heading-id="`${id}-heading`" title="Suggested starting prompts">

      <!-- Preview data: prompt text only, as saved in the demo. -->
      <div v-if="!live" class="p05-body">
        <AcornItemManagement v-if="demoItems.length" label="Starting prompts" :items="demoItems" />
        <AcornText v-else size="sm" tone="secondary"><p>New chats with this agent show no starting prompts.</p></AcornText>
      </div>

      <AcornStack v-else class="p05-body">
        <AcornText v-if="sourceLine" size="sm" tone="secondary"><p>{{ sourceLine }}</p></AcornText>
        <AcornText v-if="ownListHint" size="sm" tone="secondary"><p>{{ ownListHint }}</p></AcornText>

        <div v-if="editable" class="p05-actions">
          <AcornButton variant="secondary" size="sm"><button ref="addButton" type="button" data-p05-control="add" :disabled="disabled || atLimit || Boolean(active)" :aria-describedby="atLimit ? `${id}-limit` : undefined" @click="add"><AppIcon name="action.add" data-acorn-button-icon="start" />Add prompt</button></AcornButton>
          <AcornButton v-if="own" variant="ghost" size="sm"><button type="button" data-p05-control="defaults" :disabled="disabled || Boolean(active)" @click="useDefaults">Use defaults</button></AcornButton>
        </div>
        <AcornText v-if="editable && atLimit" size="sm" tone="secondary"><p :id="`${id}-limit`">{{ chipLimit }} of {{ chipLimit }} starting prompts. Remove one to add another.</p></AcornText>
        <div v-if="undo && !active" class="p05-actions">
          <AcornText size="sm"><p>Your own prompts were replaced by the defaults.</p></AcornText>
          <AcornButton variant="ghost" size="sm"><button type="button" data-p05-control="undo" :disabled="disabled" @click="undoDefaults">Undo</button></AcornButton>
        </div>

        <AcornItemManagement
          v-show="items.length" label="Starting prompts" :items="items" :editable="editable" reorderable
          :disabled="disabled" :editing-id="active?.key ?? null"
          apply-label="Keep prompt changes" :fallback-focus-element="addButton"
          @edit="begin" @apply="apply" @cancel="cancel" @remove="remove" @reorder="reorder"
        >
          <template #leading="{ index }">
            <AppIcon :name="iconName(chips[index].icon)" /><span class="sr-only">{{ chipIconLabel(chips[index].icon) }} icon</span>
          </template>
          <template #editor="{ index }">
            <P05PromptFields
              :id="id" :index="index" :row="rows[index]" :icon="chips[index].icon" :attempted="attempted"
              :disabled="disabled"
              @text="(field, typed) => setText(index, field, typed)" @icon="icon => setIcon(index, icon)"
            />
          </template>
        </AcornItemManagement>
        <AcornText size="sm" role="status" class="sr-only"><p>{{ announcement }}</p></AcornText>
      </AcornStack>
    </SettingsSection>
  </section>
  <slot v-else />
</template>

<style scoped>
/* Arrangement only: where the section's parts sit. Every control, text style and color is Acorn's.
   On a saved agent the section is one child of the Config page's section grid, which sets the gap
   between sections; inside, it is a single column like the page's other sections (heading and
   description, then the content), with fields as wide as the Config form's. position: relative
   contains Acorn Select's visually hidden native control (README, "Acorn gaps to file"). */
.p05 { position: relative; min-inline-size: 0; }
.p05-body { min-inline-size: 0; }
.p05-actions { display: flex; flex-wrap: wrap; align-items: center; gap: var(--acorn-space-sm); min-inline-size: 0; }
</style>
