<script setup lang="ts">
import { useNarrowCollection } from "./useNarrowCollection";
import { questionLabel } from "./evaluation-format";
import { computed, ref, useId } from "vue";
import { AcornButton, AcornCollection, AcornContentSection, AcornDataTable, AcornMenu, AcornMenuItem, AcornStack, AcornTooltip } from "@es-agentflow/acorn-ui-vue";
import type { AcornDataTableInstance, CollectionActionRequestDetail, CollectionValue, DataTableValue, MenuSelectDetail } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import TableRecordIdentity from "../../tables/TableRecordIdentity.vue";
import type { CaseInput, Turn } from "../../../lib/evaluations/contracts";
import { toolsActiveElement } from "../../../lib/tools-focus";

interface QuestionRow {
  id: string;
  questionIndex: number;
  turnIndex: number;
  position: string;
  turn: Turn;
}

const props = defineProps<{ questions: CaseInput[]; editable: boolean; disabled: boolean;
  draft?: boolean; firstQuestionAction?: boolean; headingSize?: 'sm' | 'md' | 'lg' }>();
const emit = defineEmits<{
  open: [questionIndex: number, turnIndex: number, opener: HTMLElement | null];
  add: [opener: HTMLElement | null];
  "add-follow-up": [questionIndex: number, opener: HTMLElement | null];
  import: [opener: HTMLElement | null];
}>();
const headingId = useId();
const heading = ref<HTMLElement | null>(null);
const addButton = ref<HTMLButtonElement | null>(null);
const search = ref("");
const rows = computed<QuestionRow[]>(() => props.questions.flatMap((question, questionIndex) => question.turns.map((turn, turnIndex) => ({
  id: `${questionIndex}:${turnIndex}`, questionIndex, turnIndex, turn,
  position: turnIndex ? `${questionIndex + 1}.${turnIndex}` : String(questionIndex + 1),
}))));
const shown = computed(() => {
  const query = search.value.trim().toLowerCase();
  return rows.value.filter(row => [questionLabel(row.turn), row.turn.expected_answer, row.position]
    .some(value => value?.toLowerCase().includes(query)));
});
const { collectionHost, narrow } = useNarrowCollection(480);
const stacked = computed(() => narrow.value && !props.draft);
const answerLabel = computed(() => props.questions[0]?.turns[0]?.reviewed_turn_count ? "Reference verdict" : "Expected answer");
const TurnTable = AcornDataTable as new () => AcornDataTableInstance<QuestionRow>;
const table = computed<DataTableValue<QuestionRow>>(() => ({
  label: "Question turns",
  rows: shown.value,
  rowKey: row => row.id,
  rowActivation: "request",
  identitySize: "compact", captionVisibility: "visually-hidden",
  rowDividers: "header-only", responsive: "priority",
  stickyHeader: props.draft,
  columns: [
    { id: "turn", label: "Turn", value: row => row.position, alignment: "end", width: "1%", responsivePriority: "secondary" },
    { id: "question", label: stacked.value ? "Question and " + answerLabel.value.toLowerCase() : "Question",
      value: row => questionLabel(row.turn) || "New question", identity: true, width: stacked.value ? "100%" : props.draft ? "40%" : "33%", responsivePriority: "primary" },
    ...stacked.value ? [] : [{ id: "answer", label: answerLabel.value, value: (row: QuestionRow) => row.turn.expected_answer || "—",
      width: props.draft ? "40%" : "33%", responsivePriority: "primary" as const }],
    ...(!props.draft ? detailColumns : props.editable ? draftColumns : []),
  ],
}));
const detailColumns: DataTableValue<QuestionRow>["columns"] = [
  { id: "required", label: "Required tools", value: row => row.turn.required_tool_calls?.length ?? 0, alignment: "end", responsivePriority: "tertiary" },
  { id: "forbidden", label: "Forbidden tools", value: row => row.turn.forbidden_tool_calls?.length ?? 0, alignment: "end", responsivePriority: "tertiary" },
];
const draftColumns: DataTableValue<QuestionRow>["columns"] = [
  { id: "edit", label: "Question editing", value: () => "", actions: true, width: "1%", alignment: "end", responsivePriority: "primary" },
];
const emptyDraft = computed(() => props.firstQuestionAction && !rows.value.length);
const collectionValue = computed<CollectionValue>(() => ({
  title: "Questions",
  placement: "embedded",
  header: "hidden",
  headingLevel: 2,
  ...(emptyDraft.value ? {} : { search: { label: "Search questions", query: search.value } }),
  showClearFilters: false,
  result: shown.value.length ? { state: "ready" }
    : !emptyDraft.value && search.value.trim() ? { state: "no-results", heading: "No matching questions" }
      : { state: "empty", heading: "No questions yet", ...(emptyDraft.value && props.editable ? {
        description: "", action: { id: "add-first-question", label: "Add first question", disabled: props.disabled },
      } : {}) },
}));

function activateRow(event: Event) {
  const { id, row } = (event as CustomEvent<{ id: string; row: HTMLTableRowElement }>).detail;
  const question = shown.value.find(item => item.id === id);
  if (question) emit("open", question.questionIndex, question.turnIndex, row);
}
function clearSearch() { search.value = ""; }
function chooseEmptyAction({ detail }: CustomEvent<CollectionActionRequestDetail>) {
  if (detail.id === "add-first-question" && props.editable && !props.disabled) emit("add", toolsActiveElement());
}
function chooseAdd({ detail }: CustomEvent<MenuSelectDetail>) {
  if (!props.editable || props.disabled) return;
  if (detail.value === "import") { emit("import", addButton.value); return; }
  clearSearch();
  if (detail.value === "question") emit("add", addButton.value);
  else if (detail.path[0] === "follow-up") emit("add-follow-up", Number(detail.value), addButton.value);
}
function focusHeading(preventScroll = true) { heading.value?.focus({ preventScroll }); }
defineExpose({ clearSearch, focusHeading, headingElement: () => heading.value });
</script>

<template>
  <AcornContentSection role="region" :aria-labelledby="headingId" body-surface="plain" layout="stacked">
    <AcornHeading slot="heading" :size="headingSize ?? (draft ? 'sm' : 'lg')"><h2 :id="headingId" ref="heading" tabindex="-1">Questions</h2></AcornHeading>
    <AcornButton v-if="editable && draft && !emptyDraft" slot="actions" variant="secondary" size="sm">
      <button type="button" :disabled="disabled" aria-haspopup="dialog"
        @click="emit('add', $event.currentTarget as HTMLElement)">Add question</button>
    </AcornButton>
    <AcornMenu v-else-if="editable && !draft" slot="actions" label="Add questions" placement="bottom-end" @menu-select="chooseAdd">
      <AcornButton variant="primary">
        <button ref="addButton" type="button" data-acorn-menu-trigger :disabled="disabled">
          Add questions<AppIcon name="action.dropdown" data-acorn-button-icon="end" />
        </button>
      </AcornButton>
      <div data-acorn-menu-content hidden>
        <AcornMenuItem value="question"><AppIcon name="action.add" /><span>Add question</span></AcornMenuItem>
        <AcornMenuItem v-if="questions.length" value="follow-up"><AppIcon name="action.add" /><span>Add follow-up</span></AcornMenuItem>
        <AcornMenu v-if="questions.length" submenu-for="follow-up" label="Add follow-up">
          <div data-acorn-menu-content hidden>
            <AcornMenuItem v-for="(question, index) in questions" :key="question.id ?? index" :value="String(index)">
              <AppIcon name="action.add" />
              <span>{{ questionLabel(question.turns[0]) || `Question ${index + 1}` }}</span>
            </AcornMenuItem>
          </div>
        </AcornMenu>
        <AcornMenuItem value="import"><AppIcon name="action.upload" /><span>Paste or import</span></AcornMenuItem>
      </div>
    </AcornMenu>
    <AcornStack>
      <slot name="coverage" />
      <AcornCollection ref="collectionHost" :max-lines="0" :value="collectionValue" @collection-query-request="search = $event.detail.query"
        @collection-clear-request="clearSearch" @collection-action-request="chooseEmptyAction">
        <TurnTable :value="table" :class="{ 'question-draft-table': draft }" @data-table-row-activate-request.prevent="activateRow">
          <template #cell="{ row, column, columnId, value }">
            <template v-if="columnId === 'question'">
              <TableRecordIdentity :name="String(value)" :action-label="String(value)" fill-available-width
                aria-haspopup="dialog" @activate="emit('open', row.questionIndex, row.turnIndex, $event.currentTarget as HTMLElement)">
                <template v-if="!draft" #label><AcornText><span class="question-answer">{{ value }}</span></AcornText></template>
              </TableRecordIdentity>
              <AcornText v-if="stacked" tone="secondary"><span class="question-answer">{{ row.turn.expected_answer || "—" }}</span></AcornText>
            </template>
            <AcornText v-else-if="columnId === 'answer'" :max-lines="draft ? 2 : 0" expandable expansion="tooltip"><span class="question-answer" :class="{ 'question-answer-preview': draft }">{{ value }}</span></AcornText>
            <AcornTooltip v-else-if="columnId === 'edit'">
              <AcornButton variant="ghost" size="icon-sm">
                <button type="button" :disabled="disabled" :aria-label="'Edit question ' + (row.questionIndex + 1) + (row.turnIndex ? ', follow-up ' + row.turnIndex : '')"
                  aria-haspopup="dialog" @click.stop="emit('open', row.questionIndex, row.turnIndex, $event.currentTarget as HTMLElement)">
                  <AppIcon name="action.edit" data-acorn-button-icon="start" />
                </button>
              </AcornButton>
              <template #content><span>{{ row.turnIndex ? 'Edit follow-up' : 'Edit question' }}</span></template>
            </AcornTooltip>
            <span v-else :data-acorn-table-numeric="column.alignment === 'end' ? '' : undefined">{{ value }}</span>
          </template>
        </TurnTable>
      </AcornCollection>
    </AcornStack>
  </AcornContentSection>
</template>

<style scoped>
.question-answer { white-space: normal; overflow-wrap: anywhere; }
:global(acorn-data-table.question-draft-table) { max-block-size: min(28rem, 42dvh); }
:global(acorn-data-table.question-draft-table th[data-acorn-table-actions]) {
  box-sizing: border-box;
  inline-size: calc(var(--acorn-control-sm-height) + var(--acorn-space-4) * 2);
}
</style>
