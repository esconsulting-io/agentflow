const BASE = "/api";
const API_TOKEN = import.meta.env.VITE_EVALS_API_TOKEN as string | undefined;

function authHeaders(): Record<string, string> {
  if (!API_TOKEN?.trim()) return {};
  return { Authorization: `Bearer ${API_TOKEN.trim()}` };
}

async function request<T>(
  path: string,
  opts?: RequestInit
): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    ...opts,
    headers: { "Content-Type": "application/json", ...authHeaders(), ...opts?.headers },
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(
      (body as Record<string, string>).error || `HTTP ${res.status}`
    );
  }
  return res.json() as Promise<T>;
}

// ---------- Types ----------

export interface Dataset {
  id: string;
  name: string;
  description: string;
  scenario_count: number;
  run_count: number;
  created_at: string;
  updated_at: string;
}

export interface Turn {
  id?: number;
  scenario_id?: string;
  turn_index: number;
  user_message: string;
  reference_response: string;
  reference_tool_calls: string[] | string;
  reference_cost: number | null;
  reference_latency_ms: number | null;
  reference_model: string | null;
}

export interface Scenario {
  id: string;
  dataset_id: string;
  source_conversation_id: string;
  agent: string;
  turn_count?: number;
  turns?: Turn[];
  created_at: string;
  updated_at: string;
}

export interface Run {
  id: string;
  dataset_id: string;
  tag: string;
  commit_sha: string;
  status: string;
  created_at: string;
  completed_at: string | null;
}

export interface Score {
  id?: number;
  run_id: string;
  scenario_id: string;
  turn_index: number;
  quality: number;
  correctness: number;
  completeness: number;
  tool_selection: number;
  formatting: number;
  safety: number;
  tool_f1: number;
  latency_ms: number;
  cost_usd: number;
  actual_tool_calls: string;
  actual_response: string;
  reasoning: string;
  tag?: string;
  run_date?: string;
}

export interface RunSummary {
  run_id: string;
  tag: string;
  created_at: string;
  avg_quality: number;
  avg_correctness: number;
  avg_completeness: number;
  avg_tool_selection: number;
  avg_formatting: number;
  avg_safety: number;
  turn_count: number;
}

// ---------- Datasets ----------

export const getDatasets = () => request<Dataset[]>("/datasets");

export const createDataset = (data: { id?: string; name: string; description?: string }) =>
  request<{ id: string }>("/datasets", {
    method: "POST",
    body: JSON.stringify(data),
  });

// ---------- Scenarios ----------

export const getScenarios = (datasetId?: string) =>
  request<Scenario[]>(
    `/scenarios${datasetId ? `?dataset_id=${datasetId}` : ""}`
  );

export const getScenario = (id: string) =>
  request<Scenario & { turns: Turn[] }>(`/scenarios?id=${id}`);

export const saveScenario = (data: {
  id?: string;
  dataset_id: string;
  agent?: string;
  source_conversation_id?: string;
  turns: Partial<Turn>[];
}) =>
  request<{ id: string }>("/scenarios", {
    method: "POST",
    body: JSON.stringify(data),
  });

export const deleteScenario = (id: string) =>
  request<{ deleted: string }>(`/scenarios?id=${id}`, { method: "DELETE" });

// ---------- Runs ----------

export const getRuns = (datasetId?: string) =>
  request<Run[]>(`/runs${datasetId ? `?dataset_id=${datasetId}` : ""}`);

export const getRun = (id: string) =>
  request<Run & { scores: Score[] }>(`/runs?id=${id}`);

export const createRun = (data: {
  id?: string;
  dataset_id: string;
  tag: string;
  commit_sha?: string;
  status?: string;
  scores?: Partial<Score>[];
}) =>
  request<{ id: string }>("/runs", {
    method: "POST",
    body: JSON.stringify(data),
  });

// ---------- Scores ----------

export const getScoresForRun = (runId: string) =>
  request<Score[]>(`/scores?run_id=${runId}`);

export const getScoreHistory = (scenarioId: string) =>
  request<Score[]>(`/scores?scenario_id=${scenarioId}`);

export const getRunSummaries = (datasetId: string) =>
  request<RunSummary[]>("/scores", {
    method: "POST",
    body: JSON.stringify({ action: "summary", dataset_id: datasetId }),
  });

export const compareRuns = (runIds: string[]) =>
  request<RunSummary[]>("/scores", {
    method: "POST",
    body: JSON.stringify({ action: "compare", run_ids: runIds }),
  });

// ---------- Import ----------

export const importDataset = (data: {
  dataset_id: string;
  dataset_name?: string;
  scenarios: unknown[];
}) =>
  request<{ dataset_id: string; scenarioCount: number; turnCount: number }>(
    "/import",
    { method: "POST", body: JSON.stringify(data) }
  );
