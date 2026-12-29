import assert from "node:assert/strict";
import { test } from "node:test";
import { createWorkspaceRuntime, localUrl } from "../src/elements/runtime.ts";
import { safeReturnTo } from "../src/lib/auth-session.ts";

const origin = "https://host.example.com";
const page = { id: "records", label: "Records", path: "/records", descendants: true };

test("administration stays on the host and respects enabled areas", () => {
  const runtime = createWorkspaceRuntime();
  const limited = createWorkspaceRuntime({ areas: ["configuration"] });
  for (const path of ["/configuration/agents", "/lab/experiments", "/context/files"]) {
    assert.equal(runtime.allowed(path), true);
    assert.equal(localUrl(path, origin).origin, origin);
    assert.equal(limited.allowed(path), path.startsWith("/configuration/"));
  }
});

test("host routes preserve deep links without claiming siblings, callbacks or off-site URLs", () => {
  const runtime = createWorkspaceRuntime({ areas: ["chat"], navigation: [
    { label: "Work", pages: [page, { id: "draft", label: "Draft", path: "/records/new", hidden: true }] },
  ] });
  const registered = (path: string) => Boolean(runtime.match(path));
  assert.equal(runtime.match("/records/new")?.id, "draft");
  assert.equal(runtime.match("/records/12")?.id, "records");
  assert.equal(runtime.allowed("/lab/experiments"), false);
  assert.equal(runtime.allowed("/chat/conversations"), true);
  const deep = "/records/12?detail=42#details";
  assert.equal(safeReturnTo(deep, origin, registered), deep);
  assert.equal(safeReturnTo(deep, origin), "/");
  for (const path of ["/records-other", "/auth/callback", "//other.example.com/records", "/\\other.example.com/records"]) {
    assert.equal(safeReturnTo(path, origin, registered), "/");
  }
  assert.throws(() => localUrl("//other.example.com", origin), {
    name: "Error", message: "Workspace navigation requires a local path.",
  });
});

test("invalid or ambiguous page registrations fail at setup", () => {
  const invalidPage = (id: string) => ({ name: "Error", message: "Invalid, reserved or duplicate workspace page: " + id });
  for (const path of ["/chat", "/lab/a", "/mcp/oauth/callback", "/api/app", "/records/", "/records?x", "/a/../b", "/"]) {
    assert.throws(() => createWorkspaceRuntime({ navigation: [{ label: "Pages", pages: [{ ...page, path }] }] }), invalidPage(page.id));
  }
  for (const other of [{ ...page, id: "other" }, { ...page, path: "/other" }]) {
    assert.throws(() => createWorkspaceRuntime({ navigation: [{ label: "Work", pages: [page, other] }] }), invalidPage(other.id));
  }
});
