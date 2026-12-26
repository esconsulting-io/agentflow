import test from "node:test";
import assert from "node:assert/strict";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { creationJob, kbRecoveryProductPath } from "./fixtures/knowledge-base-recovery.ts";
import {
  createSdkKbRecoveryRepository,
  retireSdkKbRecoverySession,
} from "../src/lib/sdk-kb-recovery.ts";
import { KbRecoverySessionError } from "../src/lib/kb-recovery.ts";
function fixture() {
  const state = {
    owner: "sdk-user",
    tenant: "tenant-a",
    bearer: true,
    status: 200,
    calls: [] as { url: URL; headers: Headers }[],
    hold: async () => {},
  };
  const client = fixtureSession({
    endpoint: "https://kb-recovery.test",
    extra_headers: { "x-agentflow-tenant": "tenant-a", "X-AgentFlow-Scope-Id": "ambient" },
    strategy: {
      headers: async (): Promise<Record<string, string>> =>
        state.bearer ? { Authorization: "Bearer fictitious" } : {},
      refresh: async () => {
        throw Error("Unexpected refresh");
      },
    },
  });
  const repository = createSdkKbRecoveryRepository({
    client,
    session: client,
    providerId: "standalone",
    scope: kbRecoveryProductPath(),
    fetch: async (input, init) => {
      const url = new URL(String(input));
      assert.equal(init?.method, "GET");
      if (url.pathname === "/api/v1/settings")
        return Response.json({ user_id: state.owner, tenant_name: state.tenant });
      assert.equal(url.pathname, "/api/v1/batches");
      state.calls.push({ url, headers: new Headers(init.headers) });
      await state.hold();
      const job = creationJob();
      if (url.searchParams.get("operation") === "kb_refresh") job.metadata.operation = "kb_refresh";
      return Response.json(
        { jobs: [job], has_more: false, next_cursor: null },
        { status: state.status },
      );
    },
  });
  return {
    state,
    client,
    repository,
    load: () => repository.list("kb_refresh", "opaque+cursor", new AbortController().signal),
  };
}
test("Website history uses a single scoped batch page and passes the cursor unchanged", async () => {
  const { load, state } = fixture();
  assert.equal((await load()).items.length, 1);
  assert.equal(state.calls.length, 1);
  const { url, headers } = state.calls[0]!;
  assert.deepEqual(Object.fromEntries(url.searchParams), {
    operation: "kb_refresh",
    cursor: "opaque+cursor",
    limit: "25",
  });
  assert.equal(headers.get("x-agentflow-scope-id"), kbRecoveryProductPath().scope.scope_id);
  assert.deepEqual(
    JSON.parse(headers.get("x-agentflow-scope-path")!),
    creationJob().metadata.runtime_scope_snapshot.runtime_scope_path,
  );
});
test("Changed actor, tenant or missing authorization permanently retires the original activity session", async () => {
  for (const change of [{ owner: "different" }, { tenant: "different" }, { bearer: false }]) {
    const { load, state } = fixture();
    await load();
    Object.assign(state, change);
    await assert.rejects(load(), KbRecoverySessionError);
    Object.assign(state, { owner: "sdk-user", tenant: "tenant-a", bearer: true });
    await assert.rejects(load(), KbRecoverySessionError);
    assert.equal(state.calls.length, 1);
  }
});
test("Denied access never replays or keeps a readable session, while a server failure permits explicit retry", async () => {
  for (const status of [401, 403, 500]) {
    const { load, state } = fixture();
    state.status = status;
    await assert.rejects(load());
    assert.equal(state.calls.length, 1);
    state.status = 200;
    if (status === 500) await load();
    else await assert.rejects(load(), KbRecoverySessionError);
  }
});
test("Late pages cannot publish across detach, sign-out, or retirement even when transport ignores abort", async () => {
  for (const kind of ["detach", "retire", "signout"]) {
    const { state, repository, client, load } = fixture();
    const hold = Promise.withResolvers<void>(),
      entered = Promise.withResolvers<void>();
    state.hold = () => {
      entered.resolve();
      return hold.promise;
    };
    const pending = load();
    await entered.promise;
    if (kind === "signout") retireSdkKbRecoverySession(client);
    else if (kind === "detach") repository.detach();
    else repository.retire();
    hold.resolve();
    await assert.rejects(pending, KbRecoverySessionError);
    await assert.rejects(load(), KbRecoverySessionError);
  }
});
