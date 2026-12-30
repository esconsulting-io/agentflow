<script setup lang="ts">
import DrawerRegion from "../../DrawerRegion.vue";
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, toRaw, useId, watch } from "vue";
import { AcornBox, AcornButton, AcornCheckbox, AcornContentSection, AcornDisclosure, AcornFileUpload, AcornForm, AcornFormField, AcornInformationList, AcornInlineAlert, AcornInput, AcornMenu, AcornMenuItem, AcornRadio, AcornRadioGroup, AcornStack, AcornTextArea } from "@es-agentflow/acorn-ui-vue";
import type { FileUploadItem, MenuSelectDetail } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import CollectionDetailDrawer from "../../CollectionDetailDrawer.vue";
import CreateChoiceLabel from "../../CreateChoiceLabel.vue";
import CreateDialog from "../../CreateDialog.vue";
import DiscardChangesDialog from "../../DiscardChangesDialog.vue";
import CreateDrawer from "../../CreateDrawer.vue";
import CreateFormSections from "../../CreateFormSections.vue";
import ItemDetailInformation from "../../item-detail/ItemDetailInformation.vue";
import type { ItemDetailRow } from "../../item-detail/item-detail";
import EvaluationEnvironmentPicker from "./EvaluationEnvironmentPicker.vue";
import EvaluationQuestionCollection from "./EvaluationQuestionCollection.vue";
import EvaluationQuestionDrawer from "./EvaluationQuestionDrawer.vue";
import EvaluationToolBehavior from "./EvaluationToolBehavior.vue";
import { canExportCsv, exportQuestions, importQuestions } from "../../../lib/evaluations/transfer";
import EvaluationConfirmation from "./EvaluationConfirmation.vue";
import UnsavedChangesFooter from "../../settings/UnsavedChangesFooter.vue";
import { EvaluationQuestionSetError } from "../../../lib/evaluations/contracts";
import type { CaseInput, Environment, QuestionSetRepository, QuestionSet, SetInput, Turn } from "../../../lib/evaluations/contracts";
import { deepEqual } from "../../../lib/agents/draft";
import { retryRead } from "../../../lib/read-recovery";
import { confirmsQuestionSave, emptyCase, evaluationTurnTextLimit, exceedsEvaluationTurnTextLimit, newQuestionId, questionInput, questionSetInput, sameQuestionContent, sameQuestionSetContent, sameQuestionSetRevision, supportsQuestionSave } from "../../../lib/evaluations/state";

import questionTemplateUrl from "./question-set-template.csv?url";

const creationSources = [
  { id: "upload", label: "Upload", icon: "action.upload" },
  { id: "manual", label: "Add manually", icon: "action.edit" },
] as const;

const props = defineProps<{ repository: QuestionSetRepository; set: QuestionSet | null; initialDraft?: SetInput; editable: boolean; agentId?: string; creator?: string;
  createDraft?: (input: SetInput, signal: AbortSignal) => Promise<QuestionSet>;
  panelTargets?: { name: HTMLElement; actions: HTMLElement };
  createActionsTarget?: HTMLElement | null;
  saveBarTarget?: HTMLElement | null; detailHeading?: HTMLElement | null; actionsTarget?: HTMLElement | null }>();
const emit = defineEmits<{ run: [launcher: HTMLElement]; close: []; "check-catalog": []; saved: [set: QuestionSet]; "question-saved": [set: QuestionSet]; deleted: [id: string]; reloaded: [set: QuestionSet] }>();
const confirmed = shallowRef(props.set);
const catalogCreation = computed(() => !props.set && !props.initialDraft);
const creationSource = ref<(typeof creationSources)[number]["id"]>("manual");
const uploadedFile = shallowRef<FileUploadItem | null>(null);
const uploading = computed(() => uploadedFile.value?.status === "uploading");
const initial = computed(() => JSON.stringify(confirmed.value
  ? { name: confirmed.value.name, eval_environment: confirmed.value.eval_environment, questions: confirmed.value.questions }
  : props.initialDraft ?? { name: "", eval_environment: null, questions: [] }));
const value = ref<SetInput>(JSON.parse(initial.value));
const draftName = computed(() => value.value.name.trim());
const createActions = computed(() => props.panelTargets?.actions ?? props.createActionsTarget);
const canSaveIndividually = computed(() => supportsQuestionSave(confirmed.value));
const turnOrigins = new Map<string, (number | null)[]>();
const draftQuestions = new WeakSet<CaseInput>();
function origins(question: CaseInput) {
  if (!question.id) return;
  const known = turnOrigins.get(question.id);
  if (known) return known;
  const saved = confirmed.value?.questions.find(item => item.id === question.id);
  const next = question.turns.map((_, index) => saved ? index : null);
  turnOrigins.set(question.id, next);
  return next;
}
const formId = useId();
const draftQuestionFormId = useId();
const renameFormId = useId();
const importFormId = useId();
const importHeadingId = useId();
const mutationReasonId = useId();
const reserveForTesting = ref(false);
const holdoutCount = computed(() => Math.max(1, Math.round(value.value.questions.length / 5)));
const draft = computed(() => {
  const input = questionSetInput(value.value);
  if (input && reserveForTesting.value && !props.set && input.questions.length > 1 &&
      !input.questions.some(item => item.turns[0]?.review_split)) {
    const pool = [...input.questions];
    for (let i = 0; i < holdoutCount.value; i++) {
      const [question] = pool.splice(Math.floor(Math.random() * pool.length), 1);
      question!.turns[0]!.review_split = "holdout";
    }
  }
  return input;
});
const generatedDraftError = computed(() => {
  if (!props.initialDraft || draft.value) return "";
  if (value.value.questions.some(({ turns }) => turns.some(({ question, expected_answer }) =>
    exceedsEvaluationTurnTextLimit(question.trim()) || exceedsEvaluationTurnTextLimit(expected_answer.trim())))) {
    return `Each question and expected answer must be ${evaluationTurnTextLimit.toLocaleString()} characters or fewer.`;
  }
  return "Enter a name and complete every question and expected answer.";
});
const importOpen = ref(false), pasted = ref(""), transferError = ref("");
const importTarget = ref<HTMLElement | null>(null);
const importOpener = shallowRef<HTMLElement | null>(null);
let importRevision = 0;
const actionsButton = ref<HTMLButtonElement | null>(null);
const recordDialog = ref<"info" | "rename" | null>(null);
const nameInput = ref<HTMLInputElement | null>(null);
const rename = ref("");
const canExportSetCsv = computed(() => Boolean(props.set && canExportCsv(props.set)));
const mockEdits = ref(new Set<number>());
const questionCollection = ref<InstanceType<typeof EvaluationQuestionCollection> | null>(null);
const draftEdit = ref<{ index: number | null; question: CaseInput } | null>(null);
const draftMockPending = ref(false);
const draftEditOpener = shallowRef<HTMLElement | null>(null);
const draftDiscardOpen = ref(false);
const draftDiscardOrigin = shallowRef<HTMLElement | null>(null);
const draftEditHeading = computed(() => draftEdit.value?.index == null ? "Add question"
  : `${props.editable && !fieldsLocked.value ? "Edit question" : "Question"} ${draftEdit.value.index + 1}`);
const draftTurnsValid = computed(() => draftEdit.value?.question.turns.every(turn =>
  turn.question.trim() && turn.expected_answer.trim() &&
  !exceedsEvaluationTurnTextLimit(turn.question.trim()) && !exceedsEvaluationTurnTextLimit(turn.expected_answer.trim())));
const draftToolConflict = computed(() => catalogCreation.value && draftEdit.value && draftTurnsValid.value && !questionInput(draftEdit.value.question));
const draftEditValid = computed(() => draftTurnsValid.value && !draftToolConflict.value && !draftMockPending.value);
function draftTurnLengthError(text: string) {
  return exceedsEvaluationTurnTextLimit(text.trim())
    ? `Use ${evaluationTurnTextLimit.toLocaleString()} characters or fewer.` : undefined;
}

function openDraftQuestion(index: number | null, opener: HTMLElement | null) {
  if (index === null && (!props.editable || fieldsLocked.value)) return;
  const question = index === null ? emptyCase() : value.value.questions[index];
  if (!question) return;
  draftEditOpener.value = opener;
  draftMockPending.value = false;
  draftEdit.value = { index, question: JSON.parse(JSON.stringify(question)) as CaseInput };
}
function requestDraftEditClose() {
  const edit = draftEdit.value;
  if (!edit || draftDiscardOpen.value) return;
  const original = edit.index === null ? emptyCase() : value.value.questions[edit.index];
  const changed = draftMockPending.value || !sameJsonValue(edit.question, original);
  if (changed) {
    draftDiscardOrigin.value = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    draftDiscardOpen.value = true;
  } else draftEdit.value = null;
}
async function decideDraftDiscard(discard: boolean) {
  draftDiscardOpen.value = false;
  if (!discard) return;
  await nextTick();
  draftEdit.value = null;
}
async function applyDraftQuestion() {
  const edit = draftEdit.value;
  if (!edit || !props.editable || fieldsLocked.value || !draftEditValid.value) return;
  if (edit.index === null) {
    if (catalogCreation.value && !value.value.questions.length) {
      draftEditOpener.value = questionCollection.value?.headingElement() ?? null;
    }
    value.value.questions.push(edit.question);
    questionCollection.value?.clearSearch();
  } else {
    if (!value.value.questions[edit.index]) return;
    value.value.questions[edit.index] = edit.question;
  }
  draftEdit.value = null;
  await nextTick();
  if (!draftEditOpener.value?.isConnected) questionCollection.value?.focusHeading();
}
async function removeDraftQuestion() {
  const index = draftEdit.value?.index;
  if (index == null || !props.editable || fieldsLocked.value || value.value.questions.length <= 1) return;
  draftEditOpener.value = null;
  value.value.questions.splice(index, 1);
  draftEdit.value = null;
  await nextTick();
  questionCollection.value?.focusHeading();
}
const selected = shallowRef<{ questionIndex: number; turnIndex: number } | null>(null);
const questionOpener = shallowRef<HTMLElement | null>(null);
const selectedQuestion = computed(() => selected.value ? value.value.questions[selected.value.questionIndex] ?? null : null);
const canRemoveSelected = computed(() => Boolean(selected.value?.turnIndex || value.value.questions.length > 1));
function onMockEdit(index: number, active: boolean) {
  if (active) mockEdits.value.add(index); else mockEdits.value.delete(index);
}
function openQuestion(questionIndex: number, turnIndex: number, opener: HTMLElement | null) {
  if (!value.value.questions[questionIndex]?.turns[turnIndex]) return;
  questionOpener.value = opener;
  selected.value = { questionIndex, turnIndex };
  questionNotice.value = "";
  if (!questionRecovery.value) questionError.value = "";
}
function markDraft(question: CaseInput) {
  if (props.set?.questions[0]?.turns[0]?.review_split === "holdout") question.turns[0]!.review_split = "holdout";
  draftQuestions.add(question);
}
function addQuestion(opener: HTMLElement | null) {
  if (!props.editable || fieldsLocked.value) return;
  const index = value.value.questions.length;
  const question = canSaveIndividually.value ? { ...emptyCase(), id: newQuestionId() } : emptyCase();
  markDraft(question);
  value.value.questions.push(question);
  openQuestion(index, 0, opener);
}
function addFollowUp(index: number, opener: HTMLElement | null) {
  const question = value.value.questions[index];
  if (!props.editable || fieldsLocked.value || !question) return;
  const turn = question.turns.length;
  origins(question)?.push(null);
  question.turns.push({ question: "", expected_answer: "" });
  openQuestion(index, turn, opener);
}
function closeQuestion() {
  if (selected.value) onMockEdit(selected.value.questionIndex, false);
  selected.value = null;
  if (!questionOpener.value?.isConnected) void nextTick(() => questionCollection.value?.focusHeading());
}
function removeQuestion() {
  const record = selected.value;
  if (!record || !props.editable || fieldsLocked.value || !canRemoveSelected.value) return;
  questionOpener.value = null;
  const question = value.value.questions[record.questionIndex];
  if (record.turnIndex && question) {
    origins(question)?.splice(record.turnIndex, 1);
    question.turns.splice(record.turnIndex, 1);
  } else {
    if (question?.id) turnOrigins.delete(question.id);
    value.value.questions.splice(record.questionIndex, 1);
  }
  closeQuestion();
}
function changeSelectedTurn(field: "question" | "expected_answer", text: string) {
  const turn = selected.value && selectedQuestion.value?.turns[selected.value.turnIndex];
  if (!turn || !props.editable || fieldsLocked.value) return;
  turn[field] = text;
  questionNotice.value = "";
}
function changeQuestionEnvironment(environment: string | null) {
  if (!selectedQuestion.value) return;
  selectedQuestion.value.eval_environment = environment;
  questionNotice.value = "";
}
function changeQuestionTools(question: CaseInput) {
  if (!selected.value) return;
  if (selectedQuestion.value && draftQuestions.has(toRaw(selectedQuestion.value))) draftQuestions.add(question);
  value.value.questions[selected.value.questionIndex] = question;
  questionNotice.value = "";
}
function openImport(opener: HTMLElement | null = null) {
  if (!props.editable || fieldsLocked.value || mockEdits.value.size) return;
  importOpener.value = opener;
  importOpen.value = true;
}
function closeImport() {
  importRevision++;
  importOpen.value = false;
  pasted.value = "";
  transferError.value = "";
}
function appendImportedQuestions(source: string) {
  const incoming = importQuestions(source);
  const [first] = value.value.questions;
  const blank = value.value.questions.length === 1 && first?.turns.length === 1 &&
    !first.turns[0]?.question.trim() && !first.turns[0]?.expected_answer.trim() && !first.tool_mocks?.length &&
    !first.turns[0]?.required_tool_calls?.length && !first.turns[0]?.forbidden_tool_calls?.length;
  const existing = blank ? [] : value.value.questions;
  if (!questionSetInput({ ...value.value, name: "Import", questions: [...existing, ...incoming] })) {
    throw new Error("The imported questions conflict with existing question identifiers or tool settings.");
  }
  const added = canSaveIndividually.value ? incoming.map(question => ({ ...question, id: newQuestionId() })) : incoming;
  added.forEach(markDraft);
  value.value.questions = [...existing, ...added];
}
function addImported() {
  if (!props.editable || fieldsLocked.value || !importOpen.value) return;
  transferError.value = "";
  try {
    appendImportedQuestions(pasted.value);
    closeImport();
  } catch (error) { transferError.value = error instanceof Error ? error.message : "Couldn’t import these questions."; }
}
async function uploadQuestions(files: readonly File[]) {
  const file = files[0];
  if (!file || !props.editable || fieldsLocked.value || uploading.value) return;
  const item: FileUploadItem = { id: "question-file", file, status: "uploading", actions: [] };
  error.value = "";
  uploadedFile.value = item;
  try {
    const source = await file.text();
    if (lifetime.signal.aborted) return;
    appendImportedQuestions(source);
    uploadedFile.value = { ...item, status: "success", message: "Questions added for review." };
    await nextTick();
    questionCollection.value?.focusHeading(false);
  } catch (cause) {
    if (lifetime.signal.aborted) return;
    const message = cause instanceof SyntaxError ? "Correct the JSON format and choose the file again."
      : cause instanceof DOMException ? "The file couldn’t be read. Choose it again."
        : cause instanceof Error ? cause.message : "Choose a valid question file and try again.";
    uploadedFile.value = null;
    error.value = message;
  }
}
async function readFile(files: readonly File[]) {
  const file = files[0];
  if (!file) return;
  const version = ++importRevision;
  try {
    const text = await file.text();
    if (version === importRevision) { pasted.value = text; transferError.value = ""; }
  } catch {
    if (version === importRevision) transferError.value = "Couldn’t open the selected file.";
  }
}
function download(format: "json" | "csv") {
  if (!props.set) return;
  const link = document.createElement("a");
  const contents = exportQuestions(props.set, format);
  link.href = URL.createObjectURL(new Blob([contents], { type: format === "json" ? "application/json" : "text/csv" }));
  link.download = `${props.set.name}.${format}`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 0);
}
function sameJsonValue(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (a === null || b === null || typeof a !== "object" || typeof b !== "object") return false;
  const arrayA = Array.isArray(a), arrayB = Array.isArray(b);
  if (arrayA !== arrayB) return false;
  if (arrayA && arrayB) {
    if (a.length !== b.length) return false;
    for (let i = 0; i < a.length; i++) {
      if (!sameJsonValue(a[i] === undefined ? null : a[i], b[i] === undefined ? null : b[i])) return false;
    }
    return true;
  }
  const objA = a as Record<string, unknown>, objB = b as Record<string, unknown>;
  const keysA = Object.keys(objA).filter(k => objA[k] !== undefined);
  const keysB = Object.keys(objB).filter(k => objB[k] !== undefined);
  return keysA.length === keysB.length && keysA.every(k => Object.hasOwn(objB, k) && objB[k] !== undefined && sameJsonValue(objA[k], objB[k]));
}
const initialSnapshot = computed(() => JSON.parse(initial.value) as SetInput);
const dirty = computed(() => !sameJsonValue(value.value, initialSnapshot.value));
const pendingImport = computed(() => Boolean(pasted.value.trim()));
const hasEdits = computed(() => dirty.value || mockEdits.value.size > 0 || pendingImport.value);
const environment = computed({ get: () => value.value.eval_environment ?? "", set: name => { value.value.eval_environment = name || null; } });
const environments = ref<Environment[]>([]);
const environmentRows = computed<ItemDetailRow[]>(() => {
  const saved = confirmed.value;
  const current = value.value.eval_environment;
  const configuration = environments.value.find(item => item.name === current)
    ?? (saved && saved.eval_environment === current ? saved : null);
  const rows: ItemDetailRow[] = [];
  if (!props.editable && saved) {
    rows.push({ key: "environment", label: "Question set environment", value: current ?? "No environment" });
  }
  const mockedTools = configuration?.mocked_tools;
  if (mockedTools) {
    rows.push({ key: "mocked-tools", label: "Mocked tools", value: mockedTools.join(", ") || "None" });
  }
  if (configuration?.live_tools !== undefined) {
    const tools = configuration.live_tools;
    rows.push({ key: "live-tools", label: "Live tools", value: tools === null ? "All unmocked tools" : tools.join(", ") || "None" });
  }
  return rows;
});
const exclusionNotice = computed(() => {
  const count = props.set?.excluded_scenario_count;
  if (!count) return "";
  return count === 1
    ? "1 source scenario was excluded because an expected answer was missing."
    : `${count} source scenarios were excluded because expected answers were missing.`;
});
const environmentChoices = (current: string | null, fallback = "No environment (use agent tools)") => [
  { value: "", label: fallback },
  ...environments.value.map(item => ({ value: item.name, label: item.name })),
  ...(current && !environments.value.some(item => item.name === current) ? [{ value: current, label: `${current} (saved)` }] : []),
];
const busy = ref(false), error = ref(""), environmentError = ref(false), environmentLoading = ref(false);
type SetRecovery =
  | { phase: "check" | "conflict"; submitted: SetInput; id?: string }
  | { phase: "delete"; id: string };
const recovery = shallowRef<SetRecovery | null>(null);
const recoveryAction = ref<HTMLButtonElement | null>(null);
const recoveryMessage = ref(""), saveNotice = ref("");
const questionError = ref(""), questionNotice = ref("");
interface QuestionSave {
  baseline: QuestionSet;
  itemId: string;
  submitted: CaseInput;
  draftTurn: number;
  savedTurn: number;
}
const questionRecovery = shallowRef<(QuestionSave & { phase: "check" | "conflict" }) | null>(null);
const fieldsLocked = computed(() => busy.value || recovery.value !== null || questionRecovery.value !== null);
const showFooter = computed(() => Boolean(props.editable && props.set && (hasEdits.value || recovery.value && recovery.value.phase !== "delete") &&
  !(canSaveIndividually.value && selected.value)));
const savedQuestion = computed(() => {
  const id = selectedQuestion.value?.id;
  return id ? confirmed.value?.questions.find(item => item.id === id) : undefined;
});
const selectedQuestionSaved = computed(() => {
  const question = selectedQuestion.value;
  return Boolean(question && (question.id ? savedQuestion.value : !draftQuestions.has(toRaw(question))));
});
const savedTurnIndex = computed(() => {
  const question = selectedQuestion.value, turn = selected.value?.turnIndex;
  return question && turn !== undefined ? origins(question)?.[turn] : undefined;
});
const defaultTurn: Turn = emptyCase().turns[0]!;
const savedQuestionTurn = computed(() => savedQuestion.value?.turns[savedTurnIndex.value ?? -1] ?? defaultTurn);
const questionDirty = computed(() => {
  const question = selectedQuestion.value;
  const turn = question?.turns[selected.value?.turnIndex ?? -1];
  if (!question || !turn) return false;
  const saved = savedQuestion.value, original = savedQuestionTurn.value;
  return turn.question !== original.question || turn.expected_answer !== original.expected_answer ||
    !deepEqual(turn.required_tool_calls ?? [], original.required_tool_calls ?? []) ||
    !deepEqual(turn.forbidden_tool_calls ?? [], original.forbidden_tool_calls ?? []) ||
    question.eval_environment !== (saved?.eval_environment ?? null) ||
    !deepEqual(question.tool_mocks ?? [], saved?.tool_mocks ?? []);
});

function clearQuestion() {
  const question = selectedQuestion.value, selection = selected.value;
  if (!question || !selection || !props.editable || fieldsLocked.value || mockEdits.value.size) return;
  const saved = savedQuestion.value;
  question.turns[selection.turnIndex] = { ...savedQuestionTurn.value };
  question.eval_environment = saved?.eval_environment ?? null;
  question.tool_mocks = saved?.tool_mocks;
  questionNotice.value = "";
  questionError.value = "";
}

const saveQuestionDraft = computed(() => {
  const question = selectedQuestion.value, selection = selected.value, baseline = confirmed.value;
  if (!canSaveIndividually.value || !selection || !question?.id || !baseline) return null;
  const saved = savedQuestion.value;
  const changedTurn = question.turns[selection.turnIndex];
  if (!changedTurn || !saved && selection.turnIndex !== 0) return null;
  const turns = saved?.turns.slice() ?? [];
  const savedTurn = savedTurnIndex.value ?? turns.length;
  turns[savedTurn] = changedTurn;
  const candidate = { ...question, turns };
  if (saved && sameQuestionContent(candidate, saved)) return null;
  const submitted = questionInput(candidate);
  return submitted ? { baseline, itemId: question.id, submitted, draftTurn: selection.turnIndex, savedTurn } : null;
});
const questionSaveEnabled = computed(() => Boolean(props.editable && !fieldsLocked.value && !mockEdits.value.size && saveQuestionDraft.value));
const activeQuestionRecovery = computed(() => questionRecovery.value?.itemId === selectedQuestion.value?.id &&
  questionRecovery.value?.draftTurn === selected.value?.turnIndex ? questionRecovery.value : null);

function acceptQuestionSave(plan: QuestionSave, saved: QuestionSet) {
  const index = value.value.questions.findIndex(item => item.id === plan.itemId);
  const question = value.value.questions[index];
  const savedItem = saved.questions.find(item => item.id === plan.itemId);
  if (!question || !savedItem) return;
  const map = origins(question);
  const savedTurn = savedItem.turns[plan.savedTurn];
  if (!savedTurn || !map) return;
  const appended = map[plan.draftTurn] === null;
  map[plan.draftTurn] = plan.savedTurn;
  question.turns[plan.draftTurn] = savedTurn;
  question.eval_environment = savedItem.eval_environment;
  question.tool_mocks = savedItem.tool_mocks;

  let draftTurn = plan.draftTurn;
  if (appended) {
    const firstDraft = map.indexOf(null);
    if (firstDraft >= 0 && firstDraft < draftTurn) {
      question.turns.splice(firstDraft, 0, question.turns.splice(draftTurn, 1)[0]!);
      map.splice(firstDraft, 0, map.splice(draftTurn, 1)[0]!);
      draftTurn = firstDraft;
    }
  }
  let questionIndex = index;
  if (!plan.baseline.questions.some(item => item.id === plan.itemId)) {
    const firstDraft = value.value.questions.findIndex(item => !saved.questions.some(row => row.id === item.id));
    if (firstDraft >= 0 && firstDraft < index) {
      value.value.questions.splice(firstDraft, 0, value.value.questions.splice(index, 1)[0]!);
      questionIndex = firstDraft;
    }
  }
  if (selected.value) selected.value = { questionIndex, turnIndex: draftTurn };
  confirmed.value = saved;
  questionRecovery.value = null;
  questionError.value = "";
  questionNotice.value = "Question saved.";
  emit("question-saved", saved);
}

async function saveQuestion() {
  const plan = saveQuestionDraft.value;
  if (!plan || !questionSaveEnabled.value) return;
  busy.value = true;
  questionError.value = "";
  questionNotice.value = "";
  try {
    const saved = await props.repository.saveQuestion(plan.baseline, plan.itemId, plan.submitted, lifetime.signal);
    if (!lifetime.signal.aborted) acceptQuestionSave(plan, saved);
  } catch (cause) {
    if (lifetime.signal.aborted) return;
    if (cause instanceof EvaluationQuestionSetError && (cause.reason === "unconfirmed" || cause.reason === "conflict")) {
      questionRecovery.value = { ...plan, phase: cause.reason === "conflict" ? "conflict" : "check" };
      questionError.value = cause.reason === "conflict" ? "The saved question set changed. Reload it before saving again."
        : "Couldn’t confirm the save. Check the saved question before trying again.";
    } else {
      questionError.value = cause instanceof EvaluationQuestionSetError && cause.reason === "unavailable"
        ? "This workspace can’t save individual questions yet. You can save your edits from the question set."
        : "Couldn’t save the question. Your edits are still here.";
    }
  } finally { busy.value = false; }
}

function openQuestionRecovery() {
  const plan = questionRecovery.value;
  if (!plan) return;
  const index = value.value.questions.findIndex(item => item.id === plan.itemId);
  openQuestion(index, plan.draftTurn, document.activeElement instanceof HTMLElement ? document.activeElement : null);
}
function recoverQuestion() {
  const plan = questionRecovery.value;
  if (!plan || busy.value) return;
  if (plan.phase === "conflict") requestLeave(() => { void readQuestionSave(plan, true); });
  else void readQuestionSave(plan);
}
async function readQuestionSave(plan: QuestionSave, reload = false) {
  busy.value = true;
  try {
    const current = await props.repository.questionSet(plan.baseline.id, lifetime.signal);
    if (lifetime.signal.aborted) return;
    if (reload) { emit("reloaded", current); return; }
    if (confirmsQuestionSave(current, plan.baseline, plan.itemId, plan.submitted)) {
      acceptQuestionSave(plan, current);
    } else if (sameQuestionSetRevision(current, plan.baseline)) {
      questionRecovery.value = null;
      questionError.value = "";
      questionNotice.value = "The question wasn’t saved. You can try again.";
    } else {
      questionRecovery.value = { ...plan, phase: "conflict" };
      questionError.value = "The saved question set changed. Reload it before saving again.";
    }
  } catch {
    if (!lifetime.signal.aborted) questionError.value = "Couldn’t check the saved question. Try again.";
  } finally { busy.value = false; }
}
const confirmation = ref<"delete" | "leave" | null>(null), source = ref<HTMLElement | null>(null);
const requiresLeaveGuard = computed(() => draftEdit.value !== null || (props.editable && (hasEdits.value || fieldsLocked.value)));
let leave: (() => void) | undefined;
function requestLeave(proceed: () => void) {
  if (busy.value || confirmation.value || draftEdit.value) return;
  if (!requiresLeaveGuard.value) { proceed(); return; }
  source.value = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  leave = proceed;
  confirmation.value = "leave";
}
function dismissConfirmation() { leave = undefined; confirmation.value = null; }
const deleteDisabledReason = computed(() => busy.value ? 'Wait for the current operation to finish.' :
  recovery.value || questionRecovery.value ? 'Resolve the saved state before editing this question set.' : undefined);
function requestDelete(trigger: HTMLButtonElement) {
  if (!props.editable || !props.set || fieldsLocked.value || confirmation.value) return;
  source.value = trigger;
  confirmation.value = 'delete';
}
function selectRecordAction({ detail }: CustomEvent<MenuSelectDetail>) {
  if (!props.set) return;
  switch (detail.value) {
    case "info": recordDialog.value = "info"; break;
    case "json": download("json"); break;
    case "csv": if (canExportSetCsv.value) download("csv"); break;
    case "rename":
      if (props.editable && !fieldsLocked.value) {
        rename.value = value.value.name;
        recordDialog.value = "rename";
      }
      break;
    case "delete": if (actionsButton.value) requestDelete(actionsButton.value); break;
  }
}
function applyName() {
  const name = rename.value.trim();
  if (!props.editable || fieldsLocked.value || !name) return;
  value.value.name = name;
  recordDialog.value = null;
}
defineExpose({ draftName, dirty, requiresLeaveGuard, requestLeave });
const lifetime = new AbortController();
onBeforeUnmount(() => lifetime.abort());
async function loadEnvironments() {
  if (!props.editable || environmentLoading.value || lifetime.signal.aborted) return;
  environmentLoading.value = true;
  try {
    environments.value = await retryRead(signal => props.repository.environments(signal), lifetime.signal);
    environmentError.value = false;
  }
  catch { if (!lifetime.signal.aborted) environmentError.value = true; }
  finally { environmentLoading.value = false; }
}
watch(() => props.editable, editable => { if (editable && !props.initialDraft) void loadEnvironments(); }, { immediate: true });

function clear() {
  if (!props.editable || fieldsLocked.value) return;
  value.value = JSON.parse(initial.value);
  turnOrigins.clear();
  mockEdits.value.clear();
  closeImport();
  error.value = "";
  saveNotice.value = "";
}
const conflictMessage = props.initialDraft
  ? "This draft already has a saved question set. Reloading it replaces your edits."
  : "The saved question set changed. Reloading the saved version replaces your draft.";
async function save() {
  if (!props.editable || fieldsLocked.value || mockEdits.value.size || pendingImport.value || uploading.value || (props.set && !dirty.value)) return;
  const submitted = draft.value;
  if (!submitted) {
    error.value = "Complete every question and resolve conflicting tool expectations.";
    if (props.set) {
      const index = value.value.questions.findIndex(question => question.turns.some(turn => !turn.question.trim() || !turn.expected_answer.trim()));
      const turn = value.value.questions[index]?.turns.findIndex(item => !item.question.trim() || !item.expected_answer.trim());
      if (turn !== undefined && turn >= 0) openQuestion(index, turn, document.activeElement as HTMLElement | null);
    }
    return;
  }
  busy.value = true; error.value = ""; saveNotice.value = "";
  try {
    const result = !props.set && props.createDraft ? await props.createDraft(submitted, lifetime.signal)
      : await props.repository.saveSet(props.set?.id ?? null, submitted, lifetime.signal, { baseline: confirmed.value ?? undefined });
    if (!lifetime.signal.aborted) emit("saved", result);
  } catch (cause) {
    if (lifetime.signal.aborted) return;
    if (cause instanceof EvaluationQuestionSetError && (cause.reason === "unconfirmed" || cause.reason === "conflict")) {
      const phase = cause.reason === "conflict" ? "conflict" : "check";
      recovery.value = { phase, submitted, id: cause.setId };
      recoveryMessage.value = phase === "conflict" ? conflictMessage
        : cause.setId || props.initialDraft ? "Couldn’t confirm the save. Check the saved state before trying again."
          : "Couldn’t confirm the save. Check the question-set list for the new set before creating it again.";
    } else {
      error.value = props.initialDraft && cause instanceof EvaluationQuestionSetError && cause.reason === "deleted"
        ? "The question set created for this draft was deleted. Your edits are still here."
        : props.initialDraft && cause instanceof EvaluationQuestionSetError && cause.reason === "missing"
        ? "The assistant reply is no longer available. Your edits are still here."
        : props.initialDraft && cause instanceof EvaluationQuestionSetError && cause.reason === "access"
        ? "Only the chat owner can save this question set. Your edits are still here."
        : props.initialDraft && cause instanceof EvaluationQuestionSetError && cause.reason === "unavailable"
        ? "This connection cannot save generated question sets safely yet. Your edits are still here."
        : props.initialDraft ? "Couldn’t save the question set. Your edits are still here. Try saving again."
        : "Couldn’t save the question set. Try again.";
    }
  } finally {
    busy.value = false;
    if (recovery.value) void nextTick(() => recoveryAction.value?.focus());
  }
}
async function recoverSave() {
  const pending = recovery.value;
  if (busy.value || !pending) return;
  if (!pending.id) {
    if (props.initialDraft) emit("check-catalog");
    else requestLeave(() => emit("check-catalog"));
    return;
  }
  busy.value = true;
  try {
    const current = await props.repository.questionSet(pending.id, lifetime.signal);
    if (lifetime.signal.aborted) return;
    if (pending.phase === "delete") {
      recovery.value = null;
      saveNotice.value = "The question set still exists. You can try deleting it again.";
      await nextTick();
      actionsButton.value?.focus({ preventScroll: true });
    } else if (pending.phase === "conflict") emit("reloaded", current);
    else if (sameQuestionSetContent(current, pending.submitted)) emit("saved", current);
    else if (confirmed.value && sameQuestionSetRevision(current, confirmed.value)) {
      recovery.value = null;
      saveNotice.value = "The saved question set is unchanged. You can try saving again.";
      void nextTick(() => props.detailHeading?.focus({ preventScroll: true }));
    } else {
      recovery.value = { ...pending, phase: "conflict" };
      recoveryMessage.value = conflictMessage;
    }
  } catch (cause) {
    if (lifetime.signal.aborted) return;
    if (pending.phase === "delete" && cause instanceof EvaluationQuestionSetError && cause.reason === "missing") {
      emit("deleted", pending.id);
    } else recoveryMessage.value = "Couldn’t load the saved question set. Try again.";
  } finally {
    busy.value = false;
    if (recovery.value) void nextTick(() => recoveryAction.value?.focus());
  }
}
async function accept() {
  const action = confirmation.value;
  confirmation.value = null;
  if (action === "leave") {
    const proceed = leave;
    leave = undefined;
    if (proceed) proceed(); else emit("close");
    return;
  }
  if (action !== "delete" || !props.editable || !props.set || fieldsLocked.value) return;
  busy.value = true; error.value = "";
  try { await props.repository.deleteSet(props.set.id, lifetime.signal); if (!lifetime.signal.aborted) emit("deleted", props.set.id); }
  catch {
    if (!lifetime.signal.aborted) {
      recovery.value = { phase: "delete", id: props.set.id };
      recoveryMessage.value = "Couldn’t confirm deletion. Check whether the question set still exists.";
    }
  } finally {
    busy.value = false;
    if (recovery.value?.phase === "delete") void nextTick(() => recoveryAction.value?.focus());
  }
}
</script>
<template>
  <AcornInlineAlert v-if="recovery" tone="warning" announcement="polite">
    <div data-acorn-inline-alert-message><p>{{ recoveryMessage }}</p></div>
    <div data-acorn-inline-alert-actions>
      <AcornButton size="sm" variant="secondary" :loading="busy">
        <button ref="recoveryAction" type="button" :disabled="busy" @click="recoverSave">
          {{ recovery.phase === "delete" ? "Check deletion" : !recovery.id && !initialDraft ? "Check question-set list"
            : recovery.phase === "check" ? "Check saved state" : "Reload saved version" }}
        </button>
      </AcornButton>
    </div>
  </AcornInlineAlert>
  <AcornInlineAlert v-if="questionRecovery && !selected" tone="warning" announcement="polite">
    <div data-acorn-inline-alert-message><p>A question save needs your attention.</p></div>
    <div data-acorn-inline-alert-actions>
      <AcornButton size="sm" variant="secondary"><button type="button" @click="openQuestionRecovery">Review question save</button></AcornButton>
    </div>
  </AcornInlineAlert>
  <AcornContentSection v-if="saveNotice" body-surface="plain">
    <AcornText size="sm" role="status"><p>{{ saveNotice }}</p></AcornText>
  </AcornContentSection>
  <AcornInlineAlert v-if="set && error" tone="critical" announcement="polite">
    <div data-acorn-inline-alert-message><p>{{ error }}</p></div>
  </AcornInlineAlert>
  <EvaluationQuestionCollection v-if="set" ref="questionCollection" :questions="value.questions"
    :environment="value.eval_environment" :editable="editable && !set.questions[0]?.turns[0]?.reviewed_turn_count" :disabled="fieldsLocked"
    @open="openQuestion" @add="addQuestion" @add-follow-up="addFollowUp" @import="openImport">
    <template v-if="!set.questions[0]?.turns[0]?.reviewed_turn_count" #settings>
      <AcornStack gap="--acorn-space-sm" role="group" aria-label="Evaluation environment settings">
        <AcornForm v-if="editable" layout="vertical" control-size="md">
          <form :id="formId" @submit.prevent="save">
            <EvaluationEnvironmentPicker v-model="environment" label="Question set environment"
              :choices="environmentChoices(value.eval_environment)" :disabled="fieldsLocked"
              :loading="environmentLoading" :failed="environmentError" :retry="loadEnvironments" />
          </form>
        </AcornForm>
        <ItemDetailInformation v-if="environmentRows.length" :rows="environmentRows" flush />
      </AcornStack>
    </template>
    <template v-if="exclusionNotice" #coverage>
      <AcornInlineAlert tone="warning" announcement="polite">
        <div data-acorn-inline-alert-message><p>{{ exclusionNotice }}</p></div>
      </AcornInlineAlert>
    </template>
  </EvaluationQuestionCollection>
  <AcornForm v-else layout="vertical" control-size="md">
    <form :id="formId" @submit.prevent="save">
      <component :is="catalogCreation ? CreateFormSections : AcornStack">
        <AcornStack>
          <AcornRadioGroup v-if="catalogCreation" class="question-entry-methods" appearance="tiles" orientation="horizontal">
            <fieldset data-acorn-fieldset :disabled="!editable || fieldsLocked || uploading">
              <legend class="sr-only">Question entry method</legend>
              <div class="question-entry-options" data-acorn-radio-options>
                <AcornRadio v-for="option in creationSources" :key="option.id">
                  <label>
                    <input v-model="creationSource" type="radio" :name="formId + '-source'" :value="option.id">
                    <AppIcon :name="option.icon" data-acorn-radio-icon />
                    <CreateChoiceLabel>{{ option.label }}</CreateChoiceLabel>
                  </label>
                </AcornRadio>
              </div>
            </fieldset>
          </AcornRadioGroup>
          <Teleport :to="panelTargets?.name ?? 'body'" :disabled="!panelTargets">
            <AcornInput><AcornFormField label="Name">
              <input v-model="value.name" :form="formId" maxlength="255" required placeholder="Name the question set"
                :readonly="!editable || !!recovery" :disabled="busy">
            </AcornFormField></AcornInput>
          </Teleport>
          <AcornStack v-if="editable && catalogCreation" gap="--acorn-space-sm" role="group" aria-label="Evaluation environment settings">
            <AcornCheckbox v-if="value.questions.length > 1 && !value.questions.some(item => item.turns[0]?.review_split)">
              <label><input v-model="reserveForTesting" type="checkbox" :disabled="fieldsLocked">Set aside {{ holdoutCount }} random {{ holdoutCount === 1 ? 'question' : 'questions' }} for independent testing</label>
            </AcornCheckbox>
            <EvaluationEnvironmentPicker v-model="environment" label="Question set environment"
              :choices="environmentChoices(value.eval_environment)" :disabled="fieldsLocked"
              :loading="environmentLoading" :failed="environmentError" :retry="loadEnvironments" />
            <ItemDetailInformation v-if="environmentRows.length" :rows="environmentRows" flush />
          </AcornStack>
        </AcornStack>
        <AcornContentSection v-if="catalogCreation && creationSource === 'upload'" layout="stacked" body-surface="plain">
          <AcornHeading slot="heading" size="md"><h2>Question file</h2></AcornHeading>
          <AcornButton slot="actions" variant="link" size="sm">
            <a :href="questionTemplateUrl" download="question-set-template.csv">Download CSV template</a>
          </AcornButton>
          <AcornFileUpload variant="area" presentation="list" :items="uploadedFile ? [uploadedFile] : []"
            :label="value.questions.length ? 'Choose another question file' : 'Choose question file'"
            description="CSV, TSV, or JSON. Each question needs an expected answer."
            @file-upload-select-request="uploadQuestions($event.detail.files)">
            <input type="file" aria-label="Question file" data-acorn-file-upload-input accept=".csv,.tsv,.json"
              :disabled="!editable || fieldsLocked || uploading">
          </AcornFileUpload>
        </AcornContentSection>
        <EvaluationQuestionCollection v-if="initialDraft || creationSource === 'manual' || value.questions.length"
          ref="questionCollection" :questions="value.questions" :environment="value.eval_environment"
          :editable="editable" :disabled="fieldsLocked || uploading" :first-question-action="catalogCreation" :heading-size="catalogCreation ? 'md' : undefined"
          draft @open="(index, _, opener) => openDraftQuestion(index, opener)" @add="openDraftQuestion(null, $event)" />
        <AcornInlineAlert v-if="initialDraft && (error || generatedDraftError)" tone="critical">
          <div data-acorn-inline-alert-message><p>{{ error || generatedDraftError }}</p></div>
        </AcornInlineAlert>
        <AcornText v-else-if="error" size="sm" role="alert"><p>{{ error }}</p></AcornText>
        <Teleport v-if="editable" :to="createActions ?? 'body'" :disabled="!createActions">
          <div class="eval-actions">
            <AcornButton variant="primary" :size="panelTargets ? 'sm' : undefined" :loading="busy"><button type="submit" :form="formId" :disabled="fieldsLocked || !!mockEdits.size || pendingImport || uploading || !draft">{{ initialDraft && busy ? "Saving question set…" : "Save question set" }}</button></AcornButton>
          </div>
        </Teleport>
      </component>
    </form>
  </AcornForm>
  <Teleport v-if="!set" to="body">
    <CreateDialog :open="draftEdit !== null" :title="draftEditHeading" :form-id="draftQuestionFormId"
      :submit-label="editable && !fieldsLocked ? (draftEdit?.index == null ? 'Add question' : catalogCreation ? 'Update question' : 'Update draft question') : undefined"
      :submit-disabled="!draftEditValid"
      :initial-focus="null" :return-focus="draftEditOpener" @close="requestDraftEditClose">
      <AcornForm v-if="draftEdit" layout="vertical" control-size="md">
        <form :id="draftQuestionFormId" @submit.prevent="applyDraftQuestion">
          <AcornStack>
            <AcornStack v-for="(turn, index) in draftEdit.question.turns" :key="index" gap="--acorn-space-sm">
              <AcornTextArea>
                <AcornFormField :label="index === 0 ? 'Question' : `Follow-up ${index}`" :error-message="draftTurnLengthError(turn.question)">
                  <textarea v-model="turn.question" rows="3" required :readonly="!editable || fieldsLocked"
                    placeholder="Enter a question"></textarea>
                </AcornFormField>
              </AcornTextArea>
              <AcornTextArea>
                <AcornFormField :label="index === 0 ? 'Expected answer' : `Expected answer for follow-up ${index}`" :error-message="draftTurnLengthError(turn.expected_answer)">
                  <textarea v-model="turn.expected_answer" rows="3" required :readonly="!editable || fieldsLocked"
                    placeholder="Enter the expected answer"></textarea>
                </AcornFormField>
              </AcornTextArea>
              <AcornButton v-if="index > 0 && editable && !fieldsLocked" variant="ghost" size="sm">
                <button type="button" @click="draftEdit.question.turns.splice(index, 1)">Remove follow-up {{ index }}</button>
              </AcornButton>
            </AcornStack>
            <AcornDisclosure v-if="catalogCreation" label="Question settings" content-gap="--acorn-space-md">
              <EvaluationEnvironmentPicker :model-value="draftEdit.question.eval_environment ?? ''" label="Question environment"
                :choices="environmentChoices(draftEdit.question.eval_environment, value.eval_environment ? 'Use question set environment' : 'No environment')"
                :disabled="fieldsLocked" :loading="environmentLoading" :failed="environmentError" :retry="loadEnvironments"
                @update:model-value="draftEdit.question.eval_environment = $event || null" />
              <EvaluationToolBehavior :repository="repository" :question="draftEdit.question" :number="(draftEdit.index ?? value.questions.length) + 1"
                :editable="editable" :busy="fieldsLocked" :agent-id="agentId" @update="draftEdit.question = $event"
                @invalid="draftMockPending = $event" />
            </AcornDisclosure>
            <AcornInlineAlert v-if="draftToolConflict" tone="critical">
              <div data-acorn-inline-alert-message><p>Required and forbidden tool names must be distinct. Check the tool expectations for this question.</p></div>
            </AcornInlineAlert>
            <div v-if="editable && !fieldsLocked" class="eval-actions">
              <AcornButton variant="secondary" size="sm"><button type="button" @click="draftEdit.question.turns.push({ question: '', expected_answer: '' })">Add follow-up</button></AcornButton>
              <AcornButton v-if="draftEdit.index !== null && value.questions.length > 1" variant="ghost" size="sm">
                <button type="button" @click="removeDraftQuestion">Remove question</button>
              </AcornButton>
            </div>
          </AcornStack>
        </form>
      </AcornForm>
    </CreateDialog>
    <DiscardChangesDialog :open="draftDiscardOpen" :return-focus="draftDiscardOrigin" title="Discard question edits?"
      message="Unapplied changes to this question will be lost." @decide="decideDraftDiscard" />
  </Teleport>
  <Teleport v-if="editable && importOpen && importTarget" :to="importTarget">
    <AcornStack>
      <AcornTextArea><AcornFormField label="Question data" help-text="Paste JSON, CSV or TSV with a question and expected answer for each turn."
        :error-message="transferError || undefined">
        <textarea v-model="pasted" rows="4" :readonly="fieldsLocked"></textarea>
      </AcornFormField></AcornTextArea>
      <AcornFileUpload variant="button" presentation="compact" label="Choose question file" @file-upload-select-request="readFile($event.detail.files)">
        <input type="file" aria-label="Question file" data-acorn-file-upload-input accept=".csv,.tsv,.json" :disabled="fieldsLocked">
      </AcornFileUpload>
      <div v-if="!set" class="eval-actions">
        <AcornButton variant="secondary" size="sm"><button type="button" :disabled="fieldsLocked" @click="addImported">Import questions</button></AcornButton>
        <AcornButton variant="ghost" size="sm"><button type="button" @click="closeImport">Close import</button></AcornButton>
      </div>
    </AcornStack>
  </Teleport>
  <Teleport v-if="set && actionsTarget" :to="actionsTarget">
    <AcornStack direction="inline" gap="--acorn-space-sm">
      <AcornMenu label="Question set actions" placement="bottom-end" @menu-select="selectRecordAction">
        <AcornButton variant="secondary" size="sm">
          <button ref="actionsButton" type="button" data-acorn-menu-trigger aria-label="More actions" :aria-description="deleteDisabledReason">
            <AppIcon name="action.more" data-acorn-button-icon="start" />
          </button>
        </AcornButton>
        <div data-acorn-menu-content hidden>
          <AcornMenuItem value="info"><AppIcon name="status.info" /><span>See info</span></AcornMenuItem>
          <AcornMenuItem v-if="editable" value="rename" aria-label="Rename question set" :disabled="fieldsLocked"
            :aria-describedby="deleteDisabledReason ? mutationReasonId : undefined">
            <AppIcon name="action.edit" />
            <span data-acorn-row-copy>
              <span data-acorn-row-label>Rename question set</span>
              <span v-if="deleteDisabledReason" :id="mutationReasonId" data-acorn-row-reason>{{ deleteDisabledReason }}</span>
            </span>
          </AcornMenuItem>
          <AcornMenuItem value="json"><AppIcon name="action.download" /><span>Export JSON</span></AcornMenuItem>
          <AcornMenuItem v-if="canExportSetCsv" value="csv"><AppIcon name="action.download" /><span>Export CSV</span></AcornMenuItem>
          <template v-if="editable">
            <hr>
            <AcornMenuItem value="delete" destructive aria-label="Delete question set" :disabled="fieldsLocked"
              :aria-describedby="deleteDisabledReason ? mutationReasonId + '-delete' : undefined">
              <AppIcon name="action.remove" />
              <span data-acorn-row-copy>
                <span data-acorn-row-label>Delete question set</span>
                <span v-if="deleteDisabledReason" :id="mutationReasonId + '-delete'" data-acorn-row-reason>{{ deleteDisabledReason }}</span>
              </span>
            </AcornMenuItem>
          </template>
        </div>
      </AcornMenu>
      <AcornButton variant="primary" size="sm">
        <button type="button" :disabled="fieldsLocked || hasEdits || !set.questions.length" @click="emit('run', $event.currentTarget as HTMLElement)">Run evaluation</button>
      </AcornButton>
    </AcornStack>
  </Teleport>
  <CollectionDetailDrawer v-if="recordDialog === 'info'" label="Question set info" dismiss-label="Close question set info"
    size="sm" :return-focus="actionsButton" @close="recordDialog = null">
    <template #heading><AcornHeading size="sm"><h2 data-acorn-drawer-title>Question set info</h2></AcornHeading></template>
    <DrawerRegion>
      <AcornStack>
        <AcornInformationList density="comfortable" separators="none">
          <dl><div><dt>Creator</dt><dd>{{ creator }}</dd></div></dl>
        </AcornInformationList>
        <AcornText v-if="!editable" size="sm" tone="secondary"><p>Read-only question set</p></AcornText>
      </AcornStack>
    </DrawerRegion>
  </CollectionDetailDrawer>
  <CreateDialog v-if="set && editable" :open="recordDialog === 'rename'" title="Rename question set"
    close-aria-label="Close rename dialog"
    :form-id="renameFormId" submit-label="Apply name" :submit-disabled="fieldsLocked || !rename.trim()"
    :initial-focus="nameInput" :return-focus="actionsButton" @close="recordDialog = null">
    <AcornForm layout="vertical" control-size="md">
      <form :id="renameFormId" @submit.prevent="applyName">
        <AcornInput><AcornFormField label="Name"><input ref="nameInput" v-model="rename" maxlength="255" required></AcornFormField></AcornInput>
      </form>
    </AcornForm>
  </CreateDialog>
  <Teleport v-if="set && editable" to="body">
    <CreateDrawer :open="importOpen" title="Import questions" :heading-id="importHeadingId"
      close-aria-label="Close question import" :form-id="importFormId" submit-label="Import questions"
      :submit-disabled="fieldsLocked || !pasted.trim()" :initial-focus="null"
      :return-focus="importOpener" @close="closeImport">
      <AcornForm layout="vertical" control-size="md">
        <form :id="importFormId" ref="importTarget" @submit.prevent="addImported"></form>
      </AcornForm>
    </CreateDrawer>
  </Teleport>
  <Teleport v-if="editable && set && saveBarTarget" :to="saveBarTarget">
    <UnsavedChangesFooter placement="page" :visible="showFooter" :form="formId" :busy="busy"
      :disabled="fieldsLocked || !dirty || !!mockEdits.size || pendingImport" :clear-disabled="fieldsLocked"
      :clear-reason="recovery ? 'Resolve the saved state before clearing changes.' : undefined"
      :return-focus="detailHeading ?? null" save-label="Save question set"
      :save-reason="recovery ? 'Resolve the saved state before trying again.' : pendingImport ? 'Import or close the pending question data before saving.' : mockEdits.size ? 'Finish editing tool behavior before saving.' : !dirty ? 'Apply the changes to the question set before saving.' : undefined"
      @clear="clear" />
  </Teleport>
  <EvaluationQuestionDrawer v-if="set" :question="selectedQuestion" :question-index="selected?.questionIndex ?? 0"
    :turn-index="selected?.turnIndex ?? 0" :saved="selectedQuestionSaved" :editable="editable && !selectedQuestion?.turns[0]?.reviewed_turn_count" :locked="fieldsLocked" :removable="canRemoveSelected"
    :repository="repository" :agent-id="agentId" :shared-environment="value.eval_environment"
    :environments="environmentChoices(selectedQuestion?.eval_environment ?? null, value.eval_environment ? `Use question set environment (${value.eval_environment})` : 'No environment')"
    :environment-loading="environmentLoading" :environment-failed="environmentError" :retry-environments="loadEnvironments"
    :return-focus="questionOpener" :individual-save="canSaveIndividually" :dirty="questionDirty" :save-enabled="questionSaveEnabled" :tools-pending="mockEdits.has(selected?.questionIndex ?? -1)" :busy="busy"
    :save-error="!questionRecovery || activeQuestionRecovery ? questionError : ''" :save-notice="questionNotice"
    :save-recovery="activeQuestionRecovery?.phase" @save="saveQuestion" @clear="clearQuestion" @recover="recoverQuestion"
    @close="closeQuestion" @turn="changeSelectedTurn" @remove="removeQuestion"
    @environment="changeQuestionEnvironment" @tools="changeQuestionTools"
    @invalid="selected && onMockEdit(selected.questionIndex, $event)" />
  <EvaluationConfirmation :open="confirmation !== null" :source="source"
    :title="confirmation === 'delete' ? 'Delete this question set?' : 'Discard the changes?'"
    :message="confirmation === 'delete' ? `Delete “${set?.name}”? Saved runs keep their recorded questions.${hasEdits ? ' Unsaved edits will be discarded.' : ''}` : recovery?.phase === 'check'
      ? 'The save was unconfirmed. Closing discards your local draft.' : initialDraft ? `Changes to “${value.name || initialDraft.name}” will be lost.` : 'Changes to this question set will be lost.'"
    :confirm="confirmation === 'delete' ? 'Delete question set' : 'Discard changes'"
    :cancel="confirmation === 'delete' ? 'Keep question set' : 'Keep editing'"
    @accept="accept" @dismiss="dismissConfirmation" />
</template>
<style scoped>
.question-entry-methods[appearance="tiles"][orientation="horizontal"] > fieldset > .question-entry-options:not(:has([data-radio-description])) {
  display: flex;
}

.question-entry-options:not(:has([data-radio-description])) > * {
  flex: 1 1 8rem;
  max-inline-size: min(100%, 9.375rem);
}

.eval-actions { display: flex; flex-wrap: wrap; gap: var(--acorn-space-sm); }
</style>
