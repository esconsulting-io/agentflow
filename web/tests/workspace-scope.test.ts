import assert from "node:assert/strict";
import { test } from "node:test";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { contextUrl, createSdkScopeDirectory, loadConfiguredScopeProvider, retainScope, validateDraftPath } from "../src/lib/workspace-scope.ts";
import { sdkApiFixture, productId } from "./fixtures/sdk-agents-api.ts";
import { hierarchy } from "./fixtures/sdk-scope-directory.ts";

test('live area navigation retains tenant selection separately from explicit product and scope changes',()=>{
  const current='tenant=standalone_dev_a&provider=standalone&scopeType=tenant';
  const next=new URL(retainScope('/configuration/model-access',current),'https://app.example.invalid');assert.equal(next.searchParams.get('tenant'),'standalone_dev_a');assert.equal(next.searchParams.get('provider'),'standalone');
  const explicit=new URL(retainScope('/configuration/agents?provider=standalone&scopeType=product&scopeId=new-product',current),'https://app.example.invalid');assert.equal(explicit.searchParams.get('tenant'),'standalone_dev_a');assert.equal(explicit.searchParams.get('scopeId'),'new-product');
});

function setup() {
  const api = sdkApiFixture(), scopes = hierarchy(api);
  const client = fixtureSession({ endpoint: "https://sdk.example.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic" }) } });
  return { api, scopes, directory: createSdkScopeDirectory(client, api.fetcher), signal: new AbortController().signal };
}
test("workspace hierarchy comes from the directory and requires a single configured provider", async () => {
  const { api, scopes, directory, signal } = setup();
  assert.equal((await loadConfiguredScopeProvider(directory, signal)).provider_id, scopes.provider.provider_id);
  api.scopeProviders.push({ ...scopes.provider, provider_id: "other" });
  await assert.rejects(loadConfiguredScopeProvider(directory, signal), /one configured workspace hierarchy/);
  api.scopeProviders.length = 0;
  await assert.rejects(loadConfiguredScopeProvider(directory, signal), /one configured workspace hierarchy/);
});
test("directory requests carry stable ancestry and reject cross-parent options", async () => {
  const { api, scopes, directory, signal } = setup();
  const [provider] = await directory.providers(signal);
  assert.equal((await directory.options(provider, 1, [scopes.product], signal)).length, 2);
  const query = new URLSearchParams(api.calls.at(-1)!.search);
  assert.equal(query.get("parent_value"), productId);assert.equal(query.get("selected_product"), productId);
  api.scopeOptions.push({ ...scopes.research, parent_value: productId });
  await assert.rejects(directory.options(provider, 1, [scopes.product], signal), /Invalid workspace options/);
});
test("accepting a scope requires target, full ancestry and effective-config authorization", async () => {
  const { api, scopes, directory, signal } = setup();
  const accepted = await directory.resolve(scopes.provider, scopes.tier1.ref, signal);
  validateDraftPath(accepted, [scopes.product, scopes.support, scopes.tier1]);
  assert.throws(() => validateDraftPath(accepted, [scopes.product, scopes.operations, scopes.tier1]), /ancestry changed/);
  api.scopePaths.get(scopes.tier1.value)!.segments[1].ref = scopes.operations.ref;
  await assert.rejects(directory.resolve(scopes.provider, scopes.tier1.ref, signal), /path could not be authorized/);
  api.scopePaths.get(scopes.tier1.value)!.segments[1].ref = scopes.support.ref;
  api.failures.set("GET /api/v1/admin/scopes/effective-config", 403);
  await assert.rejects(directory.resolve(scopes.provider, scopes.tier1.ref, signal));
  api.failures.clear();api.effective.provider_id = "another-provider";
  await assert.rejects(directory.resolve(scopes.provider, scopes.tier1.ref, signal), /did not match/);
});
test("cancelled resolution cannot return an accepted context even if the HTTP boundary completes late", async () => {
  const { api, scopes, directory } = setup(), controller = new AbortController();
  let release!: () => void, started!: () => void;
  const pending = new Promise<void>(resolve => release = resolve), entered = new Promise<void>(resolve => started = resolve);
  api.setBeforeRequest(async call => { if (call.path.endsWith("/path")) { started();await pending; } });
  const resolving = directory.resolve(scopes.provider, scopes.product.ref, controller.signal);
  await entered;controller.abort();release();await assert.rejects(resolving);
});
test("context routing replaces only scope identity and retains context across product areas", async () => {
  const { directory, scopes, signal } = setup(), context = await directory.resolve(scopes.provider, scopes.support.ref, signal);
  const url = contextUrl(new URL("https://app.invalid/context/files?provider=old&scopeType=old&scopeId=old&q=test#result"), context);
  assert.equal(url, "/context/files?provider=standalone&scopeType=division&scopeId=division-support&q=test#result");
  assert.equal(retainScope("/configuration/tools?section=mcps", new URL(url, "https://app.invalid").search), "/configuration/tools?section=mcps&provider=standalone&scopeType=division&scopeId=division-support");
  const tenant = await directory.resolve(scopes.provider, null, signal);
  assert.equal(contextUrl(new URL("https://app.invalid/lab/explorer?scopeId=old"), tenant), "/lab/explorer?provider=standalone&scopeType=tenant");
});
