-- AgentFlow Evals D1 Schema

CREATE TABLE IF NOT EXISTS datasets (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  description TEXT DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS scenarios (
  id TEXT PRIMARY KEY,
  dataset_id TEXT NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
  source_conversation_id TEXT DEFAULT 'manual',
  agent TEXT NOT NULL DEFAULT 'MainAgent',
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS turns (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scenario_id TEXT NOT NULL REFERENCES scenarios(id) ON DELETE CASCADE,
  turn_index INTEGER NOT NULL DEFAULT 0,
  user_message TEXT NOT NULL,
  reference_response TEXT NOT NULL DEFAULT '',
  reference_tool_calls TEXT NOT NULL DEFAULT '[]',  -- JSON array
  reference_cost REAL,
  reference_latency_ms REAL,
  reference_model TEXT,
  UNIQUE(scenario_id, turn_index)
);

CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY,
  dataset_id TEXT NOT NULL REFERENCES datasets(id),
  tag TEXT NOT NULL,
  commit_sha TEXT DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',  -- pending, running, completed, failed
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  completed_at TEXT
);

CREATE TABLE IF NOT EXISTS scores (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  scenario_id TEXT NOT NULL,
  turn_index INTEGER NOT NULL DEFAULT 0,
  quality REAL NOT NULL DEFAULT 0,
  correctness REAL NOT NULL DEFAULT 0,
  completeness REAL NOT NULL DEFAULT 0,
  tool_selection REAL NOT NULL DEFAULT 0,
  formatting REAL NOT NULL DEFAULT 0,
  safety REAL NOT NULL DEFAULT 0,
  tool_f1 REAL NOT NULL DEFAULT 0,
  latency_ms REAL DEFAULT 0,
  cost_usd REAL DEFAULT 0,
  actual_tool_calls TEXT DEFAULT '[]',  -- JSON array
  actual_response TEXT DEFAULT '',
  reasoning TEXT DEFAULT '',
  UNIQUE(run_id, scenario_id, turn_index)
);

-- Indexes for common queries
CREATE INDEX IF NOT EXISTS idx_scenarios_dataset ON scenarios(dataset_id);
CREATE INDEX IF NOT EXISTS idx_turns_scenario ON turns(scenario_id);
CREATE INDEX IF NOT EXISTS idx_scores_run ON scores(run_id);
CREATE INDEX IF NOT EXISTS idx_scores_scenario ON scores(scenario_id);
CREATE INDEX IF NOT EXISTS idx_runs_dataset ON runs(dataset_id);
CREATE INDEX IF NOT EXISTS idx_runs_tag ON runs(tag);
