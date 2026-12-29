import type { CaseInput, SetInput, ToolMock, Turn } from "./contracts.ts";
import { questionSetInput } from "./state.ts";

const object = (value: unknown) => value !== null && typeof value === "object" && !Array.isArray(value);
const text = (value: unknown): value is string => typeof value === "string" && Boolean(value.trim());
const identifier = (value: unknown) => typeof value === "string" && value.length > 0 && value.trim() === value;
function optionalId(value: unknown): string | null {
  if (value == null) return null;
  if (!identifier(value)) throw new Error("Scenario, environment and turn IDs must be nonblank.");
  return value as string;
}
function toolNames(value: unknown): string[] {
  if (!Array.isArray(value) || !value.every(identifier)) throw new Error("Tool requirements must contain exact tool names.");
  return value;
}
function readTurn(value: unknown): Turn {
  if (!object(value)) throw new Error("Each turn needs a question and expected answer.");
  const raw = value as Record<string, unknown>;
  const question = raw.question ?? raw.user_message;
  const expected = raw.expected_answer ?? raw.reference_response;
  if (!text(question) || !text(expected)) throw new Error("Each turn needs a question and expected answer.");
  const { reviewer_type, review_split } = raw;
  const count = raw.reviewed_turn_count;
  const provenance: Pick<Turn, "reviewer_type" | "review_split"> = {};
  if (review_split === "holdout" && count === undefined && reviewer_type === undefined) {
    provenance.review_split = review_split;
  } else if (count !== undefined || reviewer_type !== undefined || review_split !== undefined) {
    if (count === undefined || (reviewer_type !== "human" && reviewer_type !== "ai" && reviewer_type !== "programmatic") ||
        (review_split !== "holdout" && review_split !== "development")) throw new Error("Invalid review source.");
    Object.assign(provenance, { reviewer_type, review_split });
  }
  if (count !== undefined && (typeof count !== "number" || !Number.isSafeInteger(count) || count < 1)) throw new Error("Invalid reviewed turn count.");
  return {
    ...provenance,
    ...(count === undefined ? {} : { reviewed_turn_count: count }),
    question: question.trim(), expected_answer: expected.trim(),
    ...(Object.hasOwn(raw, "turn_id") ? { turn_id: optionalId(raw.turn_id) } : {}),
    ...(Object.hasOwn(raw, "required_tool_calls") ? { required_tool_calls: toolNames(raw.required_tool_calls) } : {}),
    ...(Object.hasOwn(raw, "forbidden_tool_calls") ? { forbidden_tool_calls: toolNames(raw.forbidden_tool_calls) } : {}),
  };
}
function readMocks(value: unknown): ToolMock[] {
  if (!Array.isArray(value)) throw new Error("Tool mocks must be an array.");
  return value.map((item: unknown) => {
    if (!object(item)) throw new Error("A tool mock needs a tool ID, name, contract and response.");
    const mock = item as Record<string, unknown>;
    if (![mock.tool_id, mock.tool_name, mock.contract_hash].every(identifier) || !Object.hasOwn(mock, "response")) {
      throw new Error("A tool mock needs a tool ID, name, contract and response.");
    }
    return mock as unknown as ToolMock;
  });
}
function readJson(text: string): CaseInput[] {
  const raw: unknown = JSON.parse(text);
  if (!Array.isArray(raw)) throw new Error("JSON must contain an array of questions.");
  return raw.map((value: unknown, index) => {
    try {
      if (!object(value)) throw new Error("A question must be an object.");
      const item = value as Record<string, unknown>;
      if (!Array.isArray(item.turns) || !item.turns.length) throw new Error("A question needs at least one turn.");
      if (Object.hasOwn(item,"scenario_id") && Object.hasOwn(item,"id") && item.scenario_id !== item.id) throw new Error("Scenario IDs disagree.");
      const mode = item.tool_effects_mode;
      if (mode != null && mode !== "isolated" && mode !== "live") throw new Error("Invalid tool effects mode.");
      return { ...(mode != null ? { tool_effects_mode: mode } : {}), scenario_id: optionalId(item.scenario_id ?? item.id), eval_environment: optionalId(item.eval_environment),
        turns: item.turns.map(readTurn), ...(Object.hasOwn(item, "tool_mocks") ? { tool_mocks: readMocks(item.tool_mocks) } : {}) };
    } catch (error) { throw new Error(`Question ${index + 1}. ${(error as Error).message}`); }
  });
}
function readRows(source: string, separator: string): string[][] {
  const rows: string[][] = [];
  let row: string[] = [], field = "", quote = false, closed = false;
  for (let index = 0; index <= source.length; index++) {
    const char = source[index];
    if (quote) {
      if (char === undefined) throw new Error("A quoted field is missing its closing quote.");
      if (char === '"' && source[index + 1] === '"') { field += '"'; index++; }
      else if (char === '"') { quote = false; closed = true; }
      else field += char;
    } else if (char === separator || char === undefined || char === "\n" || char === "\r") {
      row.push(field); field = ""; closed = false;
      if (char !== separator) {
        if (row.some(value => value.trim())) rows.push(row);
        row = [];
        if (char === "\r" && source[index + 1] === "\n") index++;
      }
    } else if (!field && !closed && char === '"') quote = true;
    else if (closed || char === '"') throw new Error("Check the quotes around imported fields.");
    else field += char;
  }
  return rows;
}

export function importQuestions(source: string): CaseInput[] {
  const content = source.replace(/^\uFEFF/, "").trim();
  if (!content) throw new Error("Paste questions or choose a question file.");
  let questions: CaseInput[];
  if (/^[{\[]/.test(content)) questions = readJson(content);
  else {
    const [header, ...rows] = readRows(content, content.split(/\r?\n/,1)[0]?.includes("\t") ? "\t" : ",");
    if (header?.length !== 2 || header[0]?.trim() !== "question" || header[1]?.trim() !== "expected_answer") {
      throw new Error("Start CSV or TSV with the headers question and expected_answer.");
    }
    questions = rows.map(([question, answer, ...extra], i) => {
      if (extra.length || !text(question) || !text(answer)) throw new Error(`Row ${i + 2} needs a question and an expected answer.`);
      return { scenario_id: null, eval_environment: null, turns: [{ question: question.trim(), expected_answer: answer.trim() }] };
    });
  }
  if (!questionSetInput({ name: "Import", eval_environment: null, questions })) throw new Error("Check for duplicate identifiers or conflicting tool requirements.");
  return questions;
}
export function canExportCsv(set: SetInput) {
  return set.eval_environment == null && set.questions.every(item => item.tool_effects_mode == null && item.turns.length === 1 && !item.scenario_id && !item.eval_environment &&
    !item.tool_mocks?.length && item.turns.every(turn => !turn.review_split && !turn.turn_id && !turn.required_tool_calls?.length && !turn.forbidden_tool_calls?.length));
}
export function exportQuestions(set: SetInput, format: "json" | "csv") {
  if (format === "json") return JSON.stringify(set.questions.map(({ id: _id, ...item }) => ({ ...item, eval_environment: item.eval_environment ?? set.eval_environment })), null, 2);
  if (!canExportCsv(set)) throw new Error("Use JSON to retain follow-ups and tool or environment settings.");
  const quote = (value: string) => '"' + value.replaceAll('"', '""') + '"';
  return ["question,expected_answer", ...set.questions.map(({turns: [turn]}) => [quote(turn!.question), quote(turn!.expected_answer)].join(","))].join("\r\n");
}
