import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkBrandAssetsRepository,retireSdkBrandSession} from '../src/lib/sdk-brand-assets.ts';
import {createBrandAssets,type BrandWriteError} from '../src/lib/brand-assets.ts';
function fixture(){
 const state={assets:{website_url:'https://example.org',favicon_url:null as string|null,logo_url:null as string|null,icon_url:null as string|null},owner:'user-a',status:200,lost:false,reads:200,malformed:false,hold:null as Promise<void>|null,readHold:null as Promise<void>|null,onRead:null as (()=>void)|null};
 const calls:{path:string;method:string;headers:Headers;body:Record<string,unknown>}[]=[];
 const fetcher:typeof fetch=async(input,init)=>{const request=new Request(input,init),path=new URL(request.url).pathname,method=request.method,body=request.body?await request.json():{};calls.push({path,method,headers:request.headers,body});
  if(path.endsWith('/settings'))return Response.json({settings:{},user_id:state.owner,tenant_name:'tenant-a'});
  if(method==='PUT'){if(state.status!==200)return Response.json({detail:'Denied'},{status:state.status});Object.assign(state.assets,body);if(state.lost)throw Error('Acknowledgment lost');return Response.json(state.assets);}
  if(state.reads!==200)return Response.json({detail:'Read failed'},{status:state.reads});if(state.readHold){state.onRead?.();await state.readHold;}return Response.json(state.malformed?{website_url:state.assets.website_url}:state.assets);
 };
 const client=fixtureSession({endpoint:'https://brand.test',extra_headers:{'x-agentflow-tenant':'tenant-a','X-AgentFlow-Scope-Id':'ambient-product','X-AgentFlow-Scope-Type':'product'},strategy:{headers:async()=>{if(state.hold)await state.hold;return{Authorization:'Bearer fictitious-brand-owner'};},refresh:async()=>{throw Error('Unexpected refresh');}} });
 return{state,calls,client,repository:createSdkBrandAssetsRepository({client,session:client,fetch:fetcher})};
}
const signal=()=>new AbortController().signal;
test('Brand a late canonical assets response cannot escape a retired repository even when the HTTP fixture ignores cancellation',async()=>{
 const f=fixture();let release!:()=>void,entered!:()=>void;const waiting=new Promise<void>(resolve=>entered=resolve);f.state.readHold=new Promise<void>(resolve=>release=resolve);f.state.onRead=entered;const pending=f.repository.read(signal());await waiting;f.repository.retire();release();await assert.rejects(pending);
});
test('Brand uses tenant canonical assets with sparse nullable SDK updates and independent readback, stripping ambient overlays',async()=>{
 const f=fixture(),before=await f.repository.read(signal());const saved=await f.repository.write(before,{...before,logo_url:'https://example.org/logo.svg'},signal());assert.equal(saved.logo_url,'https://example.org/logo.svg');assert.deepEqual(f.calls.find(c=>c.method==='PUT')!.body,{logo_url:'https://example.org/logo.svg'});assert(f.calls.every(c=>!c.headers.has('X-AgentFlow-Scope-Id')&&!c.headers.has('X-AgentFlow-Scope-Type')));assert.equal(f.calls.filter(c=>c.path.endsWith('/brand-assets')&&c.method==='GET').length,3);await f.repository.write(saved,{...saved,logo_url:null},signal());assert.deepEqual(f.calls.filter(c=>c.method==='PUT').at(-1)!.body,{logo_url:null});f.repository.retire();
});
test('Brand preflight preserves a stale draft and current saved values without dispatching a write',async()=>{
 const f=fixture(),before=await f.repository.read(signal());f.state.assets.logo_url='https://example.org/concurrent.svg';await assert.rejects(f.repository.write(before,{...before,logo_url:'https://example.org/mine.svg'},signal()),(e:BrandWriteError)=>e.kind==='conflict'&&e.current!.logo_url===f.state.assets.logo_url);assert.equal(f.calls.filter(c=>c.method==='PUT').length,0);f.repository.retire();
});
test('Brand unknown acknowledgment checks exact edited values without replay and leaves unrelated assets intact',async()=>{
 const f=fixture(),c=createBrandAssets(f.repository,()=>{});await c.load();c.edit('logo_url','https://example.org/mine.svg');f.state.lost=true;await c.save();assert.equal(c.state.phase,'uncertain');await c.save();await c.check();assert.equal(c.state.phase,'ready');assert.equal(c.state.baseline?.website_url,'https://example.org');assert.equal(c.state.draft.logo_url,'https://example.org/mine.svg');assert.equal(f.calls.filter(c=>c.method==='PUT').length,1);c.retire();f.repository.retire();
});
test('Brand conflict reconciliation rebases untouched fields so Use my edits cannot overwrite an unrelated concurrent asset',async()=>{
 const f=fixture(),c=createBrandAssets(f.repository,()=>{});await c.load();c.edit('logo_url','https://example.org/mine.svg');f.state.assets.logo_url='https://example.org/concurrent.svg';f.state.assets.favicon_url='https://example.org/concurrent.ico';await c.save();assert.equal(c.state.phase,'conflict');assert.equal(c.state.draft.logo_url,'https://example.org/mine.svg');assert.equal(c.state.draft.favicon_url,'https://example.org/concurrent.ico');await c.save();assert.deepEqual(f.calls.find(c=>c.method==='PUT')!.body,{logo_url:'https://example.org/mine.svg'});c.retire();f.repository.retire();
});
test('Brand server permission denial retains the draft and never substitutes agent-management authorization',async()=>{
 const f=fixture(),c=createBrandAssets(f.repository,()=>{});await c.load();c.edit('logo_url','https://example.org/mine.svg');f.state.status=403;await c.save();assert.equal(c.state.phase,'forbidden');assert.equal(c.state.draft.logo_url,'https://example.org/mine.svg');await c.save();assert.equal(f.calls.filter(c=>c.method==='PUT').length,1);assert(!f.calls.some(c=>c.path.includes('/admin/')));c.retire();f.repository.retire();
});
test('Brand raw incomplete assets cannot silently become SDK null defaults',async()=>{
 const f=fixture();f.state.malformed=true;await assert.rejects(f.repository.read(signal()));f.repository.retire();
});
test('Brand owner retirement clears the draft before dispatch, including credentials still pending on the original session',async()=>{
 const f=fixture(),c=createBrandAssets(f.repository,()=>{});await c.load();c.edit('logo_url','https://example.org/private.svg');f.state.owner='other-user';await c.save();assert.equal(c.state.phase,'retired');assert.equal(c.state.draft.logo_url,'');assert.equal(f.calls.filter(c=>c.method==='PUT').length,0);f.repository.retire();
 const g=fixture(),d=createBrandAssets(g.repository,()=>{});await d.load();d.edit('logo_url','https://example.org/private.svg');let release!:()=>void;g.state.hold=new Promise<void>(resolve=>release=resolve);const count=g.calls.length,pending=d.save();retireSdkBrandSession(g.client);release();await pending;assert.equal(d.state.phase,'retired');assert.equal(g.calls.length,count);g.repository.retire();
});
