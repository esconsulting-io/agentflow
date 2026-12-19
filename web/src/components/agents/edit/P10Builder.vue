<script setup lang="ts">
import { computed, nextTick, ref, useId, watch } from "vue";
import { AcornBadge, AcornButton, AcornCheckbox, AcornEmptyState, AcornInlineAlert, AcornInput, AcornList, AcornListItem, AcornSearchInput, AcornSkeleton, AcornTabs } from "@esconsulting-io/acorn-ui-vue";
import type { TabsChangeRequestDetail } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import type { BuilderBlock, LaneRun } from "../../../lib/agents/prompt-builder";
import { builderHeadingId, openedBlock, usePromptBuilder } from "./P10BuilderState";
import { useSessionSnapshot } from "../scene-context";
import P10OrderRun from "./P10OrderRun.vue";

const builder = usePromptBuilder();
const { scene, workspace, ui, live, ready, busy, saving, selected, library, matches, optionalSelected, missing, lanes, createdStatus, localPreview, previewStale, previewOmitsInstructions, previewBlocked } = builder;
const props = defineProps<{ heading: HTMLElement | null }>();
const emit = defineEmits<{ "go-to-save-target": [] }>();
const id = useId();
const opened = computed(() => openedBlock(scene));
const conflict = computed(() => ui.value.snapshot?.conflict === true);
/**
 * Whether the conflict's note may say "Nothing was saved.": only while the most recent Save is the one that
 * saved nothing. Another section's own Save that saved something while the conflict stands ends that claim.
 * It keeps its value while a Save runs.
 */
const nothingSaved = ref(false);
const edit = useSessionSnapshot(scene.edit);
watch(() => edit.value.lastOutcome, outcome => {
  if (outcome) nothingSaved.value = outcome.status === "rejected" || (outcome.status === "partial" && outcome.completed.length === 0);
}, { immediate: true });
const failure = computed(() => ui.value.failure);
const failed = computed(() => ui.value.status === "error" && failure.value !== null && failure.value.part !== "unavailable");
const unavailable = computed(() => ui.value.status === "error" && failure.value?.part === "unavailable");
const previewing = computed(() => ui.value.previewStatus === "loading");
/** One line that says what the builder is waiting for. */
const waiting = computed(() => ui.value.status === "loading" ? "Loading prompt blocks…" : saving.value ? "Saving prompt blocks…" : previewing.value ? "Generating the preview…" : "");
interface OrderGroup { kind: "order" | "fixed"; key: string; label: string; blocks: BuilderBlock[] }
/**
 * How a lane is listed. A run of two or more reorderable blocks is an ordered list of its own; a block
 * with nothing to be reordered among (it is required, its position is fixed, or it is alone in its
 * slot) is a plain row, and consecutive plain rows share one list.
 */
function groups(lane: { label: string; runs: readonly LaneRun[] }): OrderGroup[] {
  const many = lane.runs.filter(run => run.kind === "order" && run.blocks.length > 1).length > 1;
  return lane.runs.reduce<OrderGroup[]>((list, run) => {
    const last = list.at(-1), ordered = list.filter(item => item.kind === "order").length;
    if (run.kind === "order" && run.blocks.length > 1) {
      // A run keeps its key while its blocks change places, so its list (and what it is announcing) stays.
      list.push({ kind: "order", key: `order:${run.blocks[0].slot}:${ordered}`, label: `${lane.label} order${many ? `, group ${ordered + 1}` : ""}`, blocks: [...run.blocks] });
    } else if (last?.kind === "fixed") last.blocks.push(...run.blocks);
    else list.push({ kind: "fixed", key: `fixed:${run.blocks[0].id}`, label: `${lane.label} blocks${list.some(item => item.kind === "fixed") ? `, group ${list.filter(item => item.kind === "fixed").length + 1}` : ""}`, blocks: [...run.blocks] });
    return list;
  }, []);
}
/**
 * What is not saved yet about a block, said on its library row: it is new (staged, never saved), or
 * its text has a staged change. The library lists every block either can be true of, included or not.
 */
const unsavedNote = (block: BuilderBlock) => block.staged ? "New" : block.edited ? "Edited" : "";
/** Why a block's place cannot change, when that is a property of the block and not of how many are selected. */
const fixedNote = (block: BuilderBlock) => !selected.value.has(block.id) ? "Required" : !block.canReorder ? "Fixed position" : "";

const searchField = ref<HTMLInputElement | null>(null);
const section = ref<HTMLElement | null>(null);
/** After a control of the builder has gone, focus goes to `target` unless the user has already moved it. */
async function refocus(target: () => HTMLElement | null | undefined) {
  await nextTick();
  const active = document.activeElement;
  if (!active || active === document.body || !active.isConnected) target()?.focus({ preventScroll: true });
}
// The builder finished loading (or a retry did) and what held focus was replaced: the heading takes it.
watch(() => ui.value.status, (now, before) => {
  if (now === "ready" && before === "error") void refocus(() => props.heading);
});
/**
 * The details Panel returns focus to the control that opened it. When that control has gone (its block
 * left the prompt order, the search no longer lists it, or the Preview view is showing), the block's other "View" control takes its
 * place, or the builder's heading, so closing the Panel never leaves focus on the page body.
 */
watch(() => [opened.value, builder.draft.value, ui.value.query, ui.value.view] as const, async ([blockId]) => {
  if (blockId === null) return;
  await nextTick();
  const current = scene.companion.current.value, block = builder.byId.value.get(blockId);
  // Gone, or not on screen (the other view of the builder is showing): neither can take focus.
  const usable = (element: HTMLElement | null | undefined): element is HTMLElement =>
    element?.isConnected === true && element.closest("[data-acorn-tabs-inactive]") === null;
  if (!current || openedBlock(scene) !== blockId || usable(current.returnFocus)) return;
  const label = block ? `View ${block.label} details` : "";
  current.returnFocus = [...section.value?.querySelectorAll<HTMLElement>("button[aria-label]") ?? []].find(button => button.getAttribute("aria-label") === label && usable(button)) ?? props.heading;
}, { flush: "post" });
// The reason a block was not added shows under the row that was pressed; when that row is at the foot of the screen, the reason is brought into view.
watch(() => ui.value.notice && ui.value.noticeAt?.place === "library" ? ui.value.noticeAt.blockId : "", async at => {
  if (!at) return;
  await nextTick();
  section.value?.querySelector("[data-p10-note]")?.scrollIntoView({ block: "nearest" });
}, { flush: "post" });
function changeView(event: CustomEvent<TabsChangeRequestDetail>) { if (event.detail.value === "build" || event.detail.value === "preview") ui.value.view = event.detail.value; }
function toggle(block: BuilderBlock, event: Event) {
  const input = event.target as HTMLInputElement;
  const done = input.checked ? builder.include(block.id) : builder.remove(block.id);
  // The draft decides what is checked, also when the change was not taken.
  if (!done) input.checked = selected.value.has(block.id);
  // A block that was only a staged copy leaves the library with its checkbox.
  else void refocus(() => searchField.value);
}
async function deselectAll() { if (builder.deselectAll()) { await nextTick();searchField.value?.focus({ preventScroll: true }); } }
const view = (block: BuilderBlock, event: Event) => builder.openBlock(block.id, event.currentTarget as HTMLElement);
/** A block the library no longer has is removed at once: there is nothing to add it again from, and nothing else to do with it. */
async function removeMissing(block: BuilderBlock) { if (builder.remove(block.id)) void refocus(() => props.heading); }
// A failed reload leaves its button, which was disabled while the read ran: focus goes back to it, beside the message that says so.
async function reload() { if (await builder.reload()) void refocus(() => props.heading);else if (ui.value.reload === "error") void refocus(() => document.getElementById("p10-reload")); }
</script>

<template>
  <section ref="section" class="p10" data-p10-builder :aria-labelledby="builderHeadingId">
      <!-- The one place that says what is pending. Always present, so its text is announced when it changes. -->
      <div class="p10-waiting" role="status"><AcornText v-if="waiting" size="sm" tone="secondary"><p>{{ waiting }}</p></AcornText></div>
      <AcornInlineAlert v-if="workspace.saveErrorHere.value" :key="workspace.saveAttempt.value" :tone="workspace.saveErrorTone.value" announcement="assertive" data-p10-save-error>
        <div data-acorn-inline-alert-message><p>{{ workspace.saveError.value }}</p></div>
        <div v-if="workspace.saveErrorTarget.value" data-acorn-inline-alert-actions>
          <AcornButton variant="secondary" size="sm"><button type="button" @click="emit('go-to-save-target')">Go to {{ workspace.saveErrorTarget.value.label }}</button></AcornButton>
        </div>
      </AcornInlineAlert>

      <div v-if="ui.status === 'loading' || ui.status === 'idle'" aria-busy="true"><AcornSkeleton :rows="6" :columns="1" /></div>
      <AcornEmptyState v-else-if="unavailable" :value="{
        heading: 'Prompt Builder isn’t available',
        headingLevel: 4,
        description: 'This workspace’s AgentFlow connection has no prompt block support.',
      }" />
      <AcornInlineAlert v-else-if="failed && failure" tone="critical" announcement="assertive">
        <div data-acorn-inline-alert-message><p>{{ failure.part === 'library' ? 'Couldn’t load the block library.' : 'Couldn’t load the prompt settings.' }} {{ failure.reason }}</p></div>
        <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm" :loading="ui.retrying"><button type="button" @click="builder.load()">Retry loading</button></AcornButton></div>
      </AcornInlineAlert>

      <template v-else-if="ready">
        <!-- The conflict's one message, with its action and the result of that action. -->
        <AcornInlineAlert v-if="conflict" :key="`conflict-${ui.refusals}`" tone="critical" announcement="assertive">
          <div data-acorn-inline-alert-message><p>{{ ui.reload === 'error' ? 'Couldn’t reload prompt blocks. The saved prompt changed after you opened Prompt Builder, and your changes here are unchanged.' : (nothingSaved ? 'The saved prompt changed after you opened Prompt Builder. Nothing was saved. Reloading replaces your Prompt Builder changes.' : 'The saved prompt changed after you opened Prompt Builder. Reloading replaces your Prompt Builder changes.') }}</p></div>
          <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm" :loading="ui.reload === 'loading'"><button id="p10-reload" type="button" :disabled="ui.reload === 'loading' || busy" @click="reload">Reload prompt blocks</button></AcornButton></div>
        </AcornInlineAlert>

        <AcornTabs class="surface-tabs p10-tabs" label="Prompt Builder views" :value="ui.view" controlled @tabs-change-request="changeView">
          <div data-acorn-tabs-list="underline">
            <button type="button" data-acorn-tabs-tab="build">Build</button>
            <button type="button" data-acorn-tabs-tab="preview">Preview</button>
          </div>
          <div data-acorn-tabs-panels>
            <section data-acorn-tabs-panel="build">
              <div class="p10-build">
                <section class="p10-column p10-library" :aria-labelledby="`${id}-library`">
                  <div class="p10-head">
                    <AcornHeading size="sm"><h4 :id="`${id}-library`">Block library</h4></AcornHeading>
                    <div id="p10-block-create" class="p10-create"></div>
                  </div>
                  <!-- New blocks that are left out are still created by Save changes, for good: said once, before the Save, where they are listed; and after a Save that created them while Edit stays open. Always present, so it is announced when it appears. -->
                  <div class="p10-created" role="status" data-p10-created><AcornText v-if="createdStatus" size="sm"><p>{{ createdStatus }}</p></AcornText></div>
                  <template v-if="library.length">
                    <div class="p10-search">
                      <label :for="`${id}-search`"><AcornText size="sm"><span>Search prompt blocks</span></AcornText></label>
                      <AcornSearchInput clear-label="Clear prompt block search">
                        <AcornInput size="sm"><input :id="`${id}-search`" ref="searchField" v-model="ui.query" type="text" role="searchbox" autocomplete="off" placeholder="Name, description, category or tag"></AcornInput>
                      </AcornSearchInput>
                    </div>
                    <div v-if="optionalSelected.length" class="p10-row"><AcornButton variant="ghost" size="sm"><button type="button" :disabled="busy" @click="deselectAll">Deselect all optional blocks</button></AcornButton></div>
                    <AcornList v-if="matches.length">
                      <ul aria-label="Prompt blocks" class="p10-list">
                        <li v-for="block in matches" :key="block.id" class="p10-choice-row">
                          <AcornCheckbox size="sm">
                            <label>
                              <input type="checkbox" :checked="selected.has(block.id)" :disabled="busy" :aria-labelledby="`${id}-name-${block.id}`" :aria-describedby="[unsavedNote(block) ? `${id}-unsaved-${block.id}` : '', block.description ? `${id}-about-${block.id}` : ''].filter(Boolean).join(' ') || undefined" @change="toggle(block, $event)">
                              <span class="p10-choice">
                                <span class="p10-choice-name"><span :id="`${id}-name-${block.id}`">{{ block.label }}</span><AcornBadge v-if="unsavedNote(block)" :id="`${id}-unsaved-${block.id}`" size="sm" :tone="block.staged ? 'info' : 'warning'" data-p10-unsaved>{{ unsavedNote(block) }}</AcornBadge></span>
                                <AcornText v-if="block.description" size="sm" tone="secondary"><span :id="`${id}-about-${block.id}`">{{ block.description }}</span></AcornText>
                              </span>
                            </label>
                          </AcornCheckbox>
                          <AcornButton :variant="opened === block.id ? 'secondary' : 'ghost'" size="sm"><button type="button" :aria-label="`View ${block.label} details`" :aria-expanded="opened === block.id" @click="view(block, $event)">View</button></AcornButton>
                          <!-- Why this block was not added, under the row it was pressed on. -->
                          <div v-if="ui.notice && ui.noticeAt?.place === 'library' && ui.noticeAt.blockId === block.id" class="p10-row-note" role="status" data-p10-note><AcornText size="sm"><p>{{ ui.notice }}</p></AcornText></div>
                        </li>
                      </ul>
                    </AcornList>
                    <AcornText v-else size="sm" tone="secondary"><p>No blocks match your search.</p></AcornText>
                  </template>
                  <AcornText v-else size="sm" tone="secondary"><p>This prompt has no optional blocks.</p></AcornText>
                </section>

                <section class="p10-column p10-order" :aria-labelledby="`${id}-order`">
                  <AcornHeading size="sm"><h4 :id="`${id}-order`">Prompt order</h4></AcornHeading>
                  <AcornText v-if="library.length && !optionalSelected.length" size="sm" tone="secondary"><p>No optional blocks are selected.</p></AcornText>
                  <div v-for="lane in lanes" :key="lane.lane" class="p10-lane" role="group" :aria-labelledby="`${id}-lane-${lane.lane}`" :aria-describedby="`${id}-lane-about-${lane.lane}`">
                    <div class="p10-intro">
                      <AcornHeading size="sm"><h5 :id="`${id}-lane-${lane.lane}`">{{ lane.label }}</h5></AcornHeading>
                      <AcornText size="sm" tone="secondary"><p :id="`${id}-lane-about-${lane.lane}`">{{ lane.description }}</p></AcornText>
                    </div>
                    <!-- The ordered rows inherit the page's base text size (ReorderableList has no size option); the plain rows use the same size. -->
                    <template v-for="group in groups(lane)" :key="group.key">
                      <P10OrderRun v-if="group.kind === 'order'" :label="group.label" :blocks="group.blocks" :disabled="busy" :move="builder.reorder" />
                      <AcornList v-else>
                        <ul :aria-label="group.label" class="p10-list">
                          <li v-for="block in group.blocks" :key="block.id">
                            <AcornListItem>
                              <div class="p10-intro">
                                <div class="p10-fixed"><AcornText size="lg"><span data-p10-block-name>{{ block.label }}</span></AcornText><AcornBadge v-if="fixedNote(block)" size="sm">{{ fixedNote(block) }}</AcornBadge></div>
                                <AcornText v-if="block.description" size="sm" tone="secondary"><p>{{ block.description }}</p></AcornText>
                              </div>
                              <div slot="actions"><AcornButton :variant="opened === block.id ? 'secondary' : 'ghost'" size="sm"><button type="button" :aria-label="`View ${block.label} details`" :aria-expanded="opened === block.id" @click="view(block, $event)">View</button></AcornButton></div>
                            </AcornListItem>
                          </li>
                        </ul>
                      </AcornList>
                    </template>
                  </div>
                  <!-- Selected, but deleted from the library or turned off there by someone else: no lane and no details, only the way out. -->
                  <div v-if="missing.length" class="p10-lane" role="group" :aria-labelledby="`${id}-missing`" :aria-describedby="`${id}-missing-about`">
                    <div class="p10-intro">
                      <AcornHeading size="sm"><h5 :id="`${id}-missing`">No longer available</h5></AcornHeading>
                      <AcornText size="sm" tone="secondary"><p :id="`${id}-missing-about`">Remove these blocks before saving. AgentFlow won’t accept a prompt that lists them.</p></AcornText>
                    </div>
                    <AcornList>
                      <ul aria-label="Blocks no longer available" class="p10-list">
                        <li v-for="block in missing" :key="block.id">
                          <AcornListItem>
                            <div class="p10-fixed"><AcornText size="lg"><span data-p10-block-name>{{ block.label }}</span></AcornText><AcornBadge size="sm">{{ block.missing ? 'Not in the library' : 'Turned off' }}</AcornBadge></div>
                            <div slot="actions"><AcornButton variant="secondary" size="sm"><button type="button" :aria-label="`Remove ${block.label}`" :disabled="busy" @click="removeMissing(block)">Remove</button></AcornButton></div>
                          </AcornListItem>
                        </li>
                      </ul>
                    </AcornList>
                  </div>
                </section>
              </div>
            </section>

            <section data-acorn-tabs-panel="preview">
              <div class="p10-preview">
                <div class="p10-head">
                  <AcornText v-if="live" size="sm" tone="secondary"><p>Preview the prompt assembled from the selected blocks.</p></AcornText>
                  <div v-else-if="ui.preview"><AcornBadge size="sm">Sample data</AcornBadge></div>
                  <AcornButton variant="secondary" size="sm" :loading="previewing"><button type="button" :disabled="busy && !previewing || previewBlocked !== ''" :aria-describedby="previewBlocked ? `${id}-blocked` : undefined" @click="builder.refreshPreview()">Generate preview</button></AcornButton>
                </div>
                <!-- Why AgentFlow cannot preview this draft. Nothing was sent, so this is not an error. -->
                <AcornText v-if="previewBlocked" size="sm"><p :id="`${id}-blocked`">{{ previewBlocked }}</p></AcornText>
                <!-- One alert at a time: a refresh that failed, or else a preview that is out of date. -->
                <AcornInlineAlert v-if="ui.previewStatus === 'error' && !previewBlocked" tone="critical" announcement="assertive">
                  <div data-acorn-inline-alert-message><p>Couldn’t generate the preview. {{ ui.previewReason }}</p></div>
                </AcornInlineAlert>
                <AcornInlineAlert v-else-if="ui.preview && previewStale" tone="warning" announcement="polite"><div data-acorn-inline-alert-message><p>{{ previewBlocked ? 'The draft changed after this preview was made.' : 'The draft changed after this preview was made. Generate a new preview to update it.' }}</p></div></AcornInlineAlert>
                <template v-if="ui.preview">
                  <div v-if="live"><AcornBadge size="sm">AgentFlow preview</AcornBadge></div>
                  <AcornText v-if="previewOmitsInstructions" size="sm" tone="secondary"><p>{{ live ? 'AgentFlow’s preview uses the saved agent instructions, not your unsaved text.' : 'The sample preview uses the last saved agent instructions.' }}</p></AcornText>
                  <div v-if="ui.preview.text.trim()" role="group" :aria-label="live ? 'Preview from AgentFlow' : 'Preview with sample data'"><AcornText size="sm"><p class="p10-text">{{ ui.preview.text }}</p></AcornText></div>
                  <AcornText v-else size="sm" tone="secondary"><p>{{ live ? 'AgentFlow returned an empty prompt for this draft.' : 'The sample prompt has no text.' }}</p></AcornText>
                </template>
                <div v-else-if="localPreview.trim()" role="group" aria-label="Draft preview"><AcornText size="sm"><p class="p10-text">{{ localPreview }}</p></AcornText></div>
                <AcornText v-else size="sm" tone="secondary"><p>Nothing to preview yet. Select blocks that have text.</p></AcornText>
              </div>
            </section>
          </div>
        </AcornTabs>
      </template>
  </section>
</template>

<style scoped>
/* Arrangement only: where the builder's parts sit. Every control, text style and color is Acorn's. */
.p10 { display: flex; flex-direction: column; min-inline-size: 0; min-block-size: 0; container-type: inline-size; }
.p10 > :not(.p10-tabs) { margin: var(--acorn-space-sm) var(--acorn-space-md); }
.p10-tabs, .p10-tabs > [data-acorn-tabs-panels] { display: flex; flex-direction: column; flex: 1; min-block-size: 0; }
.p10-tabs > [data-acorn-tabs-panels] > section:not([data-acorn-tabs-inactive]) { display: flex; flex: 1; min-block-size: 0; overflow: auto; }
.p10-tabs > [data-acorn-tabs-list] { margin-inline: var(--acorn-space-md); }
.p10-head { display: flex; flex-wrap: wrap; align-items: start; justify-content: space-between; gap: var(--acorn-space-sm) var(--acorn-space-md); min-inline-size: 0; }
.p10-intro { display: grid; gap: var(--acorn-space-xs); min-inline-size: 0; }
.p10-waiting:empty, .p10-create:empty, .p10-created:empty { display: none; }
.p10-build { display: grid; flex: 1; grid-auto-rows: max-content; min-inline-size: 0; align-content: start; overflow-wrap: anywhere; }
.p10-build > section, .p10-preview { padding: var(--acorn-space-md); }
.p10-library { max-block-size: min(24rem, 45dvh); overflow: auto; }
@container (min-width: 39rem) {
  .p10-build { grid-template-columns: minmax(15rem, 2fr) minmax(0, 3fr); grid-template-rows: minmax(0, 1fr); }
  .p10-build > section { overflow: auto; overscroll-behavior: contain; }
  .p10-library { max-block-size: none; }
}
.p10-column, .p10-lane, .p10-preview { display: grid; gap: var(--acorn-space-md); align-content: start; min-inline-size: 0; }
.p10-preview { flex: 1; }
.p10-search { display: grid; gap: var(--acorn-space-xs); min-inline-size: 0; }
.p10-row { display: flex; min-inline-size: 0; }
.p10-list { display: grid; gap: var(--acorn-space-sm); }
/* A library row: the choice, and its View at the row's middle. */
.p10-choice-row { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: var(--acorn-space-sm); min-inline-size: 0; }
.p10-row-note { grid-column: 1 / -1; min-inline-size: 0; }
.p10-choice { display: grid; gap: var(--acorn-space-xs); min-inline-size: 0; }
.p10-choice-name { display: flex; flex-wrap: wrap; align-items: center; gap: var(--acorn-space-xs) var(--acorn-space-sm); min-inline-size: 0; }
.p10-fixed { display: flex; flex-wrap: wrap; align-items: center; gap: var(--acorn-space-sm); min-inline-size: 0; }
/* Prompt text keeps its line breaks, at a readable measure (as Block Preview shows it). */
.p10-text { white-space: pre-wrap; overflow-wrap: anywhere; max-inline-size: 80ch; }
</style>
