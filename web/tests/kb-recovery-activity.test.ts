import test from "node:test";
import assert from "node:assert/strict";
import { creationJob, kbRecoveryProductPath } from "./fixtures/knowledge-base-recovery.ts";
import { creationPage, KbRecoverySessionError } from "../src/lib/kb-recovery.ts";
function read(jobs: unknown[], cursor: string | null = null) {
  return creationPage(
    { jobs, has_more: cursor !== null, next_cursor: cursor },
    "sdk-user",
    "standalone",
    kbRecoveryProductPath(),
    "kb_reindex",
    "previous",
  );
}
test("Creation activity only projects the user’s creation jobs without batch errors or source metadata", () => {
  const job = creationJob(),
    rebuild = creationJob();
  rebuild.metadata.config.creation = false;
  assert.deepEqual(read([rebuild, { ...job, error: "private provider error" }], "opaque:cursor"), {
    items: [
      {
        id: job.id,
        kbId: job.metadata.config.kb_id,
        createdAt: job.created_at,
        status: "completed",
        percent: 100,
      },
    ],
    nextCursor: "opaque:cursor",
  });
  assert.throws(() => read([{ ...job, created_by_user_id: "other" }]), KbRecoverySessionError);
});
test("A foreign scope, mismatched ancestor or missing scope cannot publish into the selected product", () => {
  const foreign = creationJob("other"),
    nested = creationJob(),
    unbound = creationJob();
  nested.metadata.runtime_scope_snapshot.runtime_scope_path.unshift(
    ...foreign.metadata.runtime_scope_snapshot.runtime_scope_path,
  );
  unbound.metadata.runtime_scope_snapshot.runtime_scope_path = [];
  assert.deepEqual(read([foreign, nested, unbound]).items, []);
  assert.equal(
    creationPage(
      { jobs: [unbound], has_more: false },
      "sdk-user",
      "standalone",
      null,
      "kb_reindex",
      null,
    ).items.length,
    1,
  );
});
test("Duplicate identities, wrong operations, malformed progress and stalled paging fail closed", () => {
  const job = creationJob(),
    website = creationJob();
  website.metadata.operation = "kb_refresh";
  assert.throws(() => read([job, job]));
  assert.throws(() => read([website]));
  assert.throws(() => read([{ ...job, progress: { percent: "1" } }]));
  assert.throws(() => read([], "previous"));
});
