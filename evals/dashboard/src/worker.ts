import {
  authConfigured,
  corsHeaders,
  isWriteAuthorized,
  requireValidatedId,
  resolveEntityId,
  type SecurityEnv,
  validateId,
} from "./worker-api-security";

interface Env extends SecurityEnv {
  DB: D1Database;
  ASSETS: Fetcher;
}

type ApiContext = {
  request: Request;
  env: Env;
};

function json(data: unknown, ctx: ApiContext, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json",
      ...corsHeaders(ctx.request, ctx.env),
    },
  });
}

function error(message: string, ctx: ApiContext, status = 400) {
  return json({ error: message }, ctx, status);
}

function unauthorized(ctx: ApiContext) {
  return error("Unauthorized", ctx, 401);
}

function requireWriteAuth(ctx: ApiContext): Response | null {
  if (!authConfigured(ctx.env)) {
    return null;
  }
  if (isWriteAuthorized(ctx.request, ctx.env)) {
    return null;
  }
  return unauthorized(ctx);
}

function serializeJsonColumn(value: unknown, fallback: unknown = []): string {
  if (value == null) return JSON.stringify(fallback);
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (!trimmed) return JSON.stringify(fallback);
    try {
      JSON.parse(trimmed);
      return trimmed;
    } catch {
      return JSON.stringify(fallback);
    }
  }
  // Persist arrays/objects as JSON; reject unexpected scalars with the fallback.
  if (typeof value === "object") {
    return JSON.stringify(value);
  }
  return JSON.stringify(fallback);
}

function scoreReasoning(score: Record<string, unknown>): string {
  const reasoning = score.reasoning;
  if (typeof reasoning === "string" && reasoning.trim()) return reasoning;
  const critique = score.critique;
  if (typeof critique === "string" && critique.trim()) return critique;
  return "";
}

function validatedQueryId(
  value: string | null,
  field: string,
  ctx: ApiContext
): { id: string } | { response: Response } {
  const resolved = requireValidatedId(value, field);
  if ("error" in resolved) {
    return { response: error(resolved.error, ctx) };
  }
  return { id: resolved.id };
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    const path = url.pathname;
    const method = request.method;
    const ctx: ApiContext = { request, env };

    if (!path.startsWith("/api/")) {
      return env.ASSETS.fetch(request);
    }

    if (method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: corsHeaders(request, env),
      });
    }

    try {
      if (path === "/api/health" && method === "GET") {
        // Public liveness is intentionally minimal. Deploy verification uses ok:true;
        // the UI "Import a Dataset" heading is the human-visible monorepo deploy marker.
        // Authenticated callers can request details via ?detail=1.
        const wantDetail = url.searchParams.get("detail") === "1";
        if (wantDetail && authConfigured(env) && isWriteAuthorized(request, env)) {
          return json({ ok: true, service: "agentflow-evals", repo: "agentflow" }, ctx);
        }
        return json({ ok: true }, ctx);
      }

      // ---------- DATASETS ----------
      if (path === "/api/datasets") {
        if (method === "GET") {
          const rows = await env.DB.prepare(
            `SELECT d.*,
              (SELECT COUNT(*) FROM scenarios WHERE dataset_id = d.id) as scenario_count,
              (SELECT COUNT(*) FROM runs WHERE dataset_id = d.id) as run_count
             FROM datasets d ORDER BY d.updated_at DESC`
          ).all();
          return json(rows.results, ctx);
        }
        if (method === "POST") {
          const authError = requireWriteAuth(ctx);
          if (authError) return authError;

          const body = (await request.json()) as Record<string, unknown>;
          const resolvedId = resolveEntityId(body.id);
          if ("error" in resolvedId) return error(resolvedId.error, ctx);
          const id = resolvedId.id;
          const name = body.name as string;
          if (!name) return error("name is required", ctx);
          await env.DB.prepare(
            `INSERT INTO datasets (id, name, description) VALUES (?, ?, ?)
             ON CONFLICT(id) DO UPDATE SET name=excluded.name, description=excluded.description, updated_at=datetime('now')`
          )
            .bind(id, name, (body.description as string) || "")
            .run();
          return json({ id, name }, ctx, 201);
        }
      }

      // ---------- SCENARIOS ----------
      if (path === "/api/scenarios") {
        if (method === "GET") {
          const datasetId = url.searchParams.get("dataset_id");
          const scenarioId = url.searchParams.get("id");

          if (datasetId) {
            const datasetError = validateId(datasetId, "dataset_id");
            if (datasetError) return error(datasetError, ctx);
          }

          if (scenarioId) {
            const validated = validatedQueryId(scenarioId, "id", ctx);
            if ("response" in validated) return validated.response;

            const scenario = await env.DB.prepare("SELECT * FROM scenarios WHERE id = ?")
              .bind(validated.id)
              .first();
            if (!scenario) return error("Not found", ctx, 404);
            const turns = await env.DB.prepare("SELECT * FROM turns WHERE scenario_id = ? ORDER BY turn_index")
              .bind(validated.id)
              .all();
            return json({ ...scenario, turns: turns.results }, ctx);
          }

          let query = "SELECT s.*, (SELECT COUNT(*) FROM turns WHERE scenario_id = s.id) as turn_count FROM scenarios s";
          const params: string[] = [];
          if (datasetId) {
            query += " WHERE s.dataset_id = ?";
            params.push(datasetId);
          }
          query += " ORDER BY s.created_at DESC";
          const stmt = params.length ? env.DB.prepare(query).bind(...params) : env.DB.prepare(query);
          return json((await stmt.all()).results, ctx);
        }

        if (method === "POST") {
          const authError = requireWriteAuth(ctx);
          if (authError) return authError;

          const body = (await request.json()) as Record<string, unknown>;
          const resolvedId = resolveEntityId(body.id);
          if ("error" in resolvedId) return error(resolvedId.error, ctx);
          const id = resolvedId.id;
          const datasetId = body.dataset_id as string;
          if (!datasetId) return error("dataset_id is required", ctx);
          const datasetError = validateId(datasetId, "dataset_id");
          if (datasetError) return error(datasetError, ctx);
          const turns = (body.turns as Array<Record<string, unknown>>) || [];

          const statements = [
            env.DB.prepare(
              `INSERT INTO scenarios (id, dataset_id, source_conversation_id, agent) VALUES (?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET dataset_id=excluded.dataset_id, source_conversation_id=excluded.source_conversation_id, agent=excluded.agent, updated_at=datetime('now')`
            ).bind(
              id,
              datasetId,
              (body.source_conversation_id as string) || "manual",
              (body.agent as string) || "MainAgent"
            ),
            env.DB.prepare("DELETE FROM turns WHERE scenario_id = ?").bind(id),
          ];
          for (let i = 0; i < turns.length; i++) {
            const t = turns[i];
            statements.push(
              env.DB.prepare(
                `INSERT INTO turns (scenario_id, turn_index, user_message, reference_response, reference_tool_calls, reference_cost, reference_latency_ms, reference_model)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?)`
              ).bind(
                id,
                i,
                (t.user_message as string) || "",
                (t.reference_response as string) || "",
                serializeJsonColumn(t.reference_tool_calls),
                (t.reference_cost as number) ?? null,
                (t.reference_latency_ms as number) ?? null,
                (t.reference_model as string) ?? null
              )
            );
          }
          await env.DB.batch(statements);
          return json({ id }, ctx, 201);
        }

        if (method === "DELETE") {
          const authError = requireWriteAuth(ctx);
          if (authError) return authError;

          const validated = validatedQueryId(url.searchParams.get("id"), "id", ctx);
          if ("response" in validated) return validated.response;
          await env.DB.batch([
            env.DB.prepare("DELETE FROM scores WHERE scenario_id = ?").bind(validated.id),
            env.DB.prepare("DELETE FROM scenarios WHERE id = ?").bind(validated.id),
          ]);
          return json({ deleted: validated.id }, ctx);
        }
      }

      // ---------- RUNS ----------
      if (path === "/api/runs") {
        if (method === "GET") {
          const datasetId = url.searchParams.get("dataset_id");
          const runId = url.searchParams.get("id");

          if (datasetId) {
            const datasetError = validateId(datasetId, "dataset_id");
            if (datasetError) return error(datasetError, ctx);
          }

          if (runId) {
            const validated = validatedQueryId(runId, "id", ctx);
            if ("response" in validated) return validated.response;

            const run = await env.DB.prepare("SELECT * FROM runs WHERE id = ?").bind(validated.id).first();
            if (!run) return error("Not found", ctx, 404);
            const scores = await env.DB.prepare("SELECT * FROM scores WHERE run_id = ? ORDER BY scenario_id, turn_index")
              .bind(validated.id)
              .all();
            return json({ ...run, scores: scores.results }, ctx);
          }

          let query = "SELECT * FROM runs";
          const params: string[] = [];
          if (datasetId) {
            query += " WHERE dataset_id = ?";
            params.push(datasetId);
          }
          query += " ORDER BY created_at DESC";
          const stmt = params.length ? env.DB.prepare(query).bind(...params) : env.DB.prepare(query);
          return json((await stmt.all()).results, ctx);
        }

        if (method === "POST") {
          const authError = requireWriteAuth(ctx);
          if (authError) return authError;

          const body = (await request.json()) as Record<string, unknown>;
          const resolvedId = resolveEntityId(body.id);
          if ("error" in resolvedId) return error(resolvedId.error, ctx);
          const id = resolvedId.id;
          const datasetId = body.dataset_id as string;
          const tag = body.tag as string;
          if (!datasetId || !tag) return error("dataset_id and tag required", ctx);
          const datasetError = validateId(datasetId, "dataset_id");
          if (datasetError) return error(datasetError, ctx);

          const scores = (body.scores as Array<Record<string, unknown>>) || [];
          const scoreRows: Array<{
            scenarioId: string;
            turnIndex: number;
            quality: number;
            correctness: number;
            completeness: number;
            toolSelection: number;
            formatting: number;
            safety: number;
            toolF1: number;
            latencyMs: number;
            costUsd: number;
            actualToolCalls: string;
            actualResponse: string;
            reasoning: string;
          }> = [];

          for (const s of scores) {
            const scenarioId = s.scenario_id;
            if (typeof scenarioId !== "string") return error("scenario_id is required", ctx);
            const scenarioError = validateId(scenarioId, "scenario_id");
            if (scenarioError) return error(scenarioError, ctx);
            scoreRows.push({
              scenarioId,
              turnIndex: (s.turn_index as number) ?? 0,
              quality: (s.quality as number) ?? 0,
              correctness: (s.correctness as number) ?? 0,
              completeness: (s.completeness as number) ?? 0,
              toolSelection: (s.tool_selection as number) ?? 0,
              formatting: (s.formatting as number) ?? 0,
              safety: (s.safety as number) ?? 0,
              toolF1: (s.tool_f1 as number) ?? 0,
              latencyMs: (s.latency_ms as number) ?? 0,
              costUsd: (s.cost_usd as number) ?? 0,
              actualToolCalls: serializeJsonColumn(s.actual_tool_calls),
              actualResponse: (s.actual_response as string) || "",
              reasoning: scoreReasoning(s),
            });
          }

          const statements = [
            env.DB.prepare(
              `INSERT INTO runs (id, dataset_id, tag, commit_sha, status) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET tag=excluded.tag, status=excluded.status, commit_sha=excluded.commit_sha`
            ).bind(id, datasetId, tag, (body.commit_sha as string) || "", (body.status as string) || "completed"),
            ...scoreRows.map((s) =>
              env.DB.prepare(
                `INSERT INTO scores (run_id, scenario_id, turn_index, quality, correctness, completeness, tool_selection, formatting, safety, tool_f1, latency_ms, cost_usd, actual_tool_calls, actual_response, reasoning)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                 ON CONFLICT(run_id, scenario_id, turn_index) DO UPDATE SET quality=excluded.quality, correctness=excluded.correctness, completeness=excluded.completeness, tool_selection=excluded.tool_selection, formatting=excluded.formatting, safety=excluded.safety, tool_f1=excluded.tool_f1, latency_ms=excluded.latency_ms, cost_usd=excluded.cost_usd, actual_tool_calls=excluded.actual_tool_calls, actual_response=excluded.actual_response, reasoning=excluded.reasoning`
              ).bind(
                id,
                s.scenarioId,
                s.turnIndex,
                s.quality,
                s.correctness,
                s.completeness,
                s.toolSelection,
                s.formatting,
                s.safety,
                s.toolF1,
                s.latencyMs,
                s.costUsd,
                s.actualToolCalls,
                s.actualResponse,
                s.reasoning
              )
            ),
          ];
          await env.DB.batch(statements);
          return json({ id }, ctx, 201);
        }
      }

      // ---------- SCORES ----------
      if (path === "/api/scores") {
        if (method === "GET") {
          const runId = url.searchParams.get("run_id");
          const scenarioId = url.searchParams.get("scenario_id");

          if (runId) {
            const runError = validateId(runId, "run_id");
            if (runError) return error(runError, ctx);
          }
          if (scenarioId) {
            const scenarioError = validateId(scenarioId, "scenario_id");
            if (scenarioError) return error(scenarioError, ctx);
          }

          if (scenarioId && !runId) {
            const rows = await env.DB.prepare(
              `SELECT sc.*, r.tag, r.created_at as run_date FROM scores sc JOIN runs r ON r.id = sc.run_id WHERE sc.scenario_id = ? ORDER BY r.created_at`
            )
              .bind(scenarioId)
              .all();
            return json(rows.results, ctx);
          }
          if (runId) {
            let query = "SELECT * FROM scores WHERE run_id = ?";
            const params: string[] = [runId];
            if (scenarioId) {
              query += " AND scenario_id = ?";
              params.push(scenarioId);
            }
            query += " ORDER BY scenario_id, turn_index";
            return json((await env.DB.prepare(query).bind(...params).all()).results, ctx);
          }
          return error("run_id or scenario_id required", ctx);
        }

        if (method === "POST") {
          const body = (await request.json()) as Record<string, unknown>;
          const action = body.action as string;

          if (action === "compare") {
            const runIds = body.run_ids as string[];
            if (!runIds?.length) return error("run_ids required", ctx);
            for (const runId of runIds) {
              const runError = validateId(runId, "run_id");
              if (runError) return error(runError, ctx);
            }
            const ph = runIds.map(() => "?").join(",");
            const rows = await env.DB.prepare(
              `SELECT sc.run_id, r.tag, AVG(sc.quality) as avg_quality, AVG(sc.correctness) as avg_correctness, AVG(sc.completeness) as avg_completeness, AVG(sc.tool_selection) as avg_tool_selection, AVG(sc.formatting) as avg_formatting, AVG(sc.safety) as avg_safety, AVG(sc.tool_f1) as avg_tool_f1, COUNT(*) as turn_count
               FROM scores sc JOIN runs r ON r.id = sc.run_id WHERE sc.run_id IN (${ph}) GROUP BY sc.run_id`
            )
              .bind(...runIds)
              .all();
            return json(rows.results, ctx);
          }

          if (action === "summary") {
            const datasetId = body.dataset_id as string;
            if (!datasetId) return error("dataset_id required", ctx);
            const datasetError = validateId(datasetId, "dataset_id");
            if (datasetError) return error(datasetError, ctx);
            const rows = await env.DB.prepare(
              `SELECT r.id as run_id, r.tag, r.created_at, AVG(sc.quality) as avg_quality, AVG(sc.correctness) as avg_correctness, AVG(sc.completeness) as avg_completeness, AVG(sc.tool_selection) as avg_tool_selection, AVG(sc.formatting) as avg_formatting, AVG(sc.safety) as avg_safety, COUNT(*) as turn_count
               FROM runs r JOIN scores sc ON sc.run_id = r.id WHERE r.dataset_id = ? GROUP BY r.id ORDER BY r.created_at`
            )
              .bind(datasetId)
              .all();
            return json(rows.results, ctx);
          }
          return error("Unknown action", ctx);
        }
      }

      // ---------- IMPORT ----------
      if (path === "/api/import" && method === "POST") {
        const authError = requireWriteAuth(ctx);
        if (authError) return authError;

        const body = (await request.json()) as {
          dataset_id: string;
          dataset_name?: string;
          scenarios: Array<{
            id?: unknown;
            source_conversation_id?: string;
            agent?: string;
            turns?: Array<{
              user_message: string;
              reference_response: string;
              reference_tool_calls?: string[];
              reference_cost?: number | null;
              reference_latency_ms?: number | null;
              reference_model?: string | null;
            }> | null;
          }>;
        };
        if (!body.dataset_id || !body.scenarios?.length) return error("dataset_id and scenarios[] required", ctx);
        const datasetError = validateId(body.dataset_id, "dataset_id");
        if (datasetError) return error(datasetError, ctx);

        for (const s of body.scenarios) {
          const scenarioError = validateId(s.id, "scenario_id");
          if (scenarioError) return error(scenarioError, ctx);
        }

        const statements = [
          env.DB.prepare(
            `INSERT INTO datasets (id, name) VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET updated_at=datetime('now')`
          ).bind(body.dataset_id, body.dataset_name || body.dataset_id),
        ];

        let scenarioCount = 0;
        let turnCount = 0;
        for (const s of body.scenarios) {
          const turns = Array.isArray(s.turns) ? s.turns : [];
          statements.push(
            env.DB.prepare(
              `INSERT INTO scenarios (id, dataset_id, source_conversation_id, agent) VALUES (?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET dataset_id=excluded.dataset_id, source_conversation_id=excluded.source_conversation_id, agent=excluded.agent, updated_at=datetime('now')`
            ).bind(s.id, body.dataset_id, s.source_conversation_id || "imported", s.agent || "MainAgent")
          );
          statements.push(env.DB.prepare("DELETE FROM turns WHERE scenario_id = ?").bind(s.id));
          for (let i = 0; i < turns.length; i++) {
            const t = turns[i];
            statements.push(
              env.DB.prepare(
                `INSERT INTO turns (scenario_id, turn_index, user_message, reference_response, reference_tool_calls, reference_cost, reference_latency_ms, reference_model) VALUES (?, ?, ?, ?, ?, ?, ?, ?)`
              ).bind(
                s.id,
                i,
                t.user_message || "",
                t.reference_response || "",
                serializeJsonColumn(t.reference_tool_calls),
                t.reference_cost ?? null,
                t.reference_latency_ms ?? null,
                t.reference_model ?? null
              )
            );
            turnCount++;
          }
          scenarioCount++;
        }

        await env.DB.batch(statements);
        return json({ dataset_id: body.dataset_id, scenarioCount, turnCount }, ctx, 201);
      }

      return error("Not found", ctx, 404);
    } catch (e) {
      return error(e instanceof Error ? e.message : "Internal error", ctx, 500);
    }
  },
} satisfies ExportedHandler<Env>;
