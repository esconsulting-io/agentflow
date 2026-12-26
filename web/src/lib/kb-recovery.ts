import { z } from "zod";
import type { ScopePath } from "./responses/resources/admin_scopes.ts";

export type CreationSource = "kb_reindex" | "kb_refresh";
export class KbRecoverySessionError extends Error {}

const scopeRef = z.object({ provider: z.string(), scopeType: z.string(), scopeId: z.string() });
const batch = z.object({
  created_by_user_id: z.string().min(1),
  id: z.string().min(1),
  status: z.string().min(1),
  created_at: z.iso.datetime({ offset: true, local: true }),
  progress: z.object({ percent: z.number().min(0).max(100) }),
  metadata: z.object({
    operation: z.string(),
    config: z.object({ kb_id: z.string().min(1), creation: z.boolean().optional() }),
    runtime_scope_snapshot: z
      .object({
        runtime_provider: z.string().nullable(),
        runtime_scope_path: z.array(scopeRef),
      })
      .nullish(),
  }),
});
const page = z.object({
  jobs: z.array(batch),
  has_more: z.boolean(),
  next_cursor: z.string().min(1).nullish(),
});

export function creationPage(
  raw: unknown,
  user: string,
  provider: string,
  scope: ScopePath | null,
  source: CreationSource,
  cursor: string | null,
) {
  const data = page.parse(raw);
  const nextCursor = data.next_cursor ?? null;
  if (data.has_more !== (nextCursor !== null) || (nextCursor !== null && cursor === nextCursor))
    throw Error("Invalid batch cursor");
  const items = [];
  const path = scope?.path ?? [];
  for (const job of data.jobs) {
    if (job.created_by_user_id !== user) throw new KbRecoverySessionError();
    if (job.metadata.operation !== source) throw Error("Unexpected batch operation");
    if (job.metadata.config.creation !== true) continue;
    const { id, status, progress, created_at, metadata } = job;
    const snapshot = metadata.runtime_scope_snapshot;
    if (!snapshot || (snapshot.runtime_provider !== null && snapshot.runtime_provider !== provider))
      continue;
    const refs = snapshot.runtime_scope_path;
    if (
      refs.length !== path.length ||
      !path.every(
        (ref, i) =>
          ref.provider === refs[i]!.provider &&
          ref.scope_type === refs[i]!.scopeType &&
          ref.scope_id === refs[i]!.scopeId,
      )
    )
      continue;
    items.push({
      id,
      status,
      kbId: metadata.config.kb_id,
      percent: progress.percent,
      createdAt: created_at,
    });
  }
  if (new Set(items.map((item) => item.id)).size !== items.length)
    throw Error("Duplicate creation job");
  return { items, nextCursor };
}

export interface KbRecoveryRepository {
  readonly key: string;
  list(
    source: CreationSource,
    cursor: string | null,
    signal: AbortSignal,
  ): Promise<ReturnType<typeof creationPage>>;
  detach(): void;
  retire(): void;
}
