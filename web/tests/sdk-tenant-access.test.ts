import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { createSdkTenantAccess } from '../src/lib/sdk-tenant-access.ts';
import { createSdkModelAccessRepository } from '../src/lib/sdk-model-access-repository.ts';
import { modelAccessSdkWire } from './fixtures/sdk-model-access-api.ts';
const signal = () => new AbortController().signal;
function setup() {
  const wire = modelAccessSdkWire({standalone:true});
  const observedHeaders: Headers[] = [];
  const fetcher: typeof fetch = (input, init) => { observedHeaders.push(new Headers(init?.headers)); return wire.fetcher(input, init); };
  const client = fixtureSession({endpoint:'https://sdk.example.invalid', strategy:{headers:async()=>({Authorization:'Bearer fixture-user'}),refresh:async()=>{}},
    extra_headers:{'X-AgentFlow-Tenant':'untrusted-canonical-tenant','X-AgentFlow-Scope-Provider':'standalone','X-AgentFlow-Scope-Id':'stale-product'}
  });
  return {wire, client, observedHeaders, access:createSdkTenantAccess({client,fetch:fetcher})};
}
test('tenant discovery sends no stale tenant/scope selector and selection accepts only current server options',async()=>{
  const {wire,access,observedHeaders}=setup();assert.throws(()=>access.select('standalone_dev_a'));
  const tenants=await access.list(signal());assert.deepEqual(tenants,[{tenant:'standalone_dev_a',role:'admin'},{tenant:'standalone_dev_b',role:'admin'}]);
  assert.equal(wire.calls[0].tenantHeader,null);assert.deepEqual(wire.calls[0].scopeHeaders,{});assert.equal(wire.calls[0].authenticated,true);
  assert.equal(observedHeaders[0]!.get('x-agentflow-tenant'),null);
  tenants.push({tenant:'injected-client-choice',role:'admin'});assert.throws(()=>access.select('injected-client-choice'));assert.throws(()=>access.select('unknown-from-url'));
  const selected=access.select('standalone_dev_a');assert.equal(selected.client.transport.extra_headers['x-agentflow-tenant'],'standalone_dev_a');
});
test('tenant-bound SDK clients keep independently stored Model state and remove product/scope headers',async()=>{
  const {wire,access}=setup();await access.list(signal());
  const a=access.select('standalone_dev_a'),b=access.select('standalone_dev_b');
  const first=createSdkModelAccessRepository({client:a.client,tenantId:a.tenant.tenant,fetch:wire.fetcher});
  const second=createSdkModelAccessRepository({client:b.client,tenantId:b.tenant.tenant,fetch:wire.fetcher});
  assert.equal((await first.host(signal())).tenantId,'standalone_dev_a');assert.equal((await second.host(signal())).tenantId,'standalone_dev_b');
  await first.setEmbedding!({enabled_embedding_models:['openai/text-embedding-3-large']},signal());
  assert.deepEqual((await first.readConfigurations(signal())).enabled_embedding_models,['openai/text-embedding-3-large']);
  assert.deepEqual((await second.readConfigurations(signal())).enabled_embedding_models,['openai/text-embedding-3-small']);
  assert(wire.calls.filter(item=>item.path.includes('/llm/config')).every(item=>Object.keys(item.scopeHeaders).length===0&&Boolean(item.tenantHeader)));
});
test('revoked tenant grants block stale selected-client credential submission before any mutation',async()=>{
  const {wire,access}=setup();await access.list(signal());const selected=access.select('standalone_dev_a');
  const repository=createSdkModelAccessRepository({client:selected.client,tenantId:selected.tenant.tenant,fetch:wire.fetcher});await repository.host(signal());
  const facts:any[]=[];repository.subscribeHost(value=>facts.push(value));wire.grants.set('standalone_dev_a','member');
  await assert.rejects(repository.saveProvider!({provider:'openai',api_key:'fixture-only-never-dispatched',allowed_models:[]},signal()));
  assert.equal(wire.calls.filter(item=>item.method!=='GET').length,0);assert.equal(facts.at(-1)?.canManageTenant,false);
  await access.list(signal());assert.equal(access.select('standalone_dev_a').tenant.role,'member');wire.grants.delete('standalone_dev_a');await access.list(signal());assert.throws(()=>access.select('standalone_dev_a'));
});
test('a mismatched returned tenant identity cannot hydrate Model settings or send a write',async()=>{
  const {wire,access}=setup();await access.list(signal());const selected=access.select('standalone_dev_a');
  const repository=createSdkModelAccessRepository({client:selected.client,tenantId:'standalone_dev_b',fetch:wire.fetcher});
  await assert.rejects(repository.host(signal()));await assert.rejects(repository.setSource!('byo',signal()));assert.equal(wire.calls.filter(item=>item.method!=='GET').length,0);
});
test('failed or cancelled tenant refresh clears prior options rather than admitting an old URL choice',async()=>{
  const {wire,access}=setup();await access.list(signal());wire.malformed.add('GET /api/v1/standalone/access/tenants');
  await assert.rejects(access.list(signal()));assert.throws(()=>access.select('standalone_dev_a'));wire.malformed.clear();await access.list(signal());
  const controller=new AbortController();controller.abort();await assert.rejects(access.list(controller.signal));assert.throws(()=>access.select('standalone_dev_a'));
});

test('tenant discovery refreshes an expired credential and retries once', async () => {
  const sent: (string|null)[] = [];
  let refreshes = 0;
  const auth = {
    headers: async () => ({ Authorization: 'Bearer ' + (refreshes ? 'renewed' : 'expired') }),
    refresh: async () => { refreshes++; },
  };
  const client = fixtureSession({endpoint:'https://sdk.example.invalid',strategy:auth});
  const directory = createSdkTenantAccess({client,fetch:async (_url,init) => {
    sent.push(new Headers(init?.headers).get('authorization'));
    return sent.length === 1 ? new Response(null,{status:401}) : Response.json({items:[{tenant:'allowed',role:'member'}],next_cursor:null});
  }});
  assert.deepEqual(await directory.list(signal()),[{tenant:'allowed',role:'member'}]);
  assert.deepEqual(sent,['Bearer expired','Bearer renewed']);
  assert.equal(refreshes,1);
});

test('a first person’s late membership cannot replace the next signed-in person’s choices', async () => {
  const { client } = setup();
  let person = 'first';
  client.auth.headers = async () => ({ Authorization: 'Bearer ' + person });
  let release!: () => void, arrived!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  const sent = new Promise<void>(resolve => { arrived = resolve; });
  const directory = createSdkTenantAccess({ client, fetch: async (_input, init) => {
    const first = new Headers(init?.headers).get('Authorization') === 'Bearer first';
    if (first) { arrived(); await pending; }
    return Response.json({items:[{tenant:first ? 'old' : 'current', role:'member'}], next_cursor:null});
  }});
  const previous = directory.list(signal());
  await sent;
  person = 'second';
  directory.clear();
  await directory.list(signal());
  release();
  await assert.rejects(previous, /Authorized tenants could not be loaded/);
  assert.throws(() => directory.select('old'), /Choose an authorized tenant/);
  assert.equal(directory.select('current').tenant.role, 'member');
});
