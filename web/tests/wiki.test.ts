import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkWikiRepository,retireSdkWikiSession} from '../src/lib/sdk-wiki-repository.ts';
import {createWikiEditor,WikiSessionChangedError,WikiWriteError,type WikiPage,type WikiRepository} from '../src/lib/wiki.ts';
import {sdkApiFixture,authorizedPath} from './fixtures/sdk-agents-api.ts';
const initial=():WikiPage=>({path:'team/notes.md',content:'# Original notes',created_at:'2026-11-19T12:00:00',updated_at:'2026-11-19T12:01:00.123456'});
const signal=()=>new AbortController().signal;
function deferred(){let release!:()=>void;const promise=new Promise<void>(resolve=>release=resolve);return{promise,release};}
function fixture(){
 const base=sdkApiFixture();let page:WikiPage|null=initial(),owner='user-a',failure=0,settingsStatus=200,lose=false,authHold:ReturnType<typeof deferred>|null=null;
 const calls:{method:string;url:URL;body:Record<string,unknown>|null;headers:Headers}[]=[];
 const fetcher:typeof fetch=async(input,init)=>{
  const url=new URL(String(input)),method=init?.method??'GET',body=init?.body?JSON.parse(String(init.body)):null;calls.push({url,method,body,headers:new Headers(init?.headers)});
  if(url.pathname.endsWith('/settings'))return settingsStatus===200?Response.json({settings:{},user_id:owner,tenant_name:'tenant-a'}):Response.json({detail:'Preflight unavailable'},{status:settingsStatus});
  if(url.pathname.endsWith('/pages'))return Response.json({entries:page?[{...page,size_chars:page.content.length}]:[],has_more:false,next_cursor:null});
  if(method==='PUT'){
   if(failure)return Response.json({detail:'fixture rejection'},{status:failure});
   page={...initial(),path:String(body!.path),content:String(body!.content),updated_at:'2026-11-19T12:02:00.123457'};
   if(lose){lose=false;throw Error('Lost acknowledgement');}return Response.json(page);
  }
  if(method==='DELETE'){if(failure)return Response.json({detail:'fixture rejection'},{status:failure});page=null;return new Response(null,{status:204});}
  return page?Response.json(page):Response.json({detail:'Wiki page not found'},{status:404});
 };
 const client=fixtureSession({endpoint:'https://wiki.test',strategy:{headers:async()=>{if(authHold)await authHold.promise;return{Authorization:'Bearer fictitious-wiki-owner'};},refresh:async()=>{throw Error('Unexpected refresh');}},extra_headers:{'x-agentflow-tenant':'tenant-a'} });
 const repository=createSdkWikiRepository({client,session:client,context:{provider:base.scopeProviders[0]!,path:structuredClone(authorizedPath)},fetch:fetcher});
 return{client,repository,calls,setOwner(value:string){owner=value;},setPage(value:WikiPage|null){page=value;},fail(value:number){failure=value;},failSettings(value:number){settingsStatus=value;},lose(){lose=true;},hold(value:ReturnType<typeof deferred>){authHold=value;}};
}
test('Wiki SDK uses exact read versions and selected partition for save, readback and delete',async()=>{
 const f=fixture(),editor=createWikiEditor(f.repository,()=>{});await editor.open(initial().path);editor.edit();editor.change('content','# Edited notes');await editor.save();assert.equal(editor.state.phase,'view');assert.equal(editor.state.baseline?.content,'# Edited notes');
 const write=f.calls.find(call=>call.method==='PUT')!;assert.deepEqual(write.body,{path:initial().path,content:'# Edited notes',expected_updated_at:initial().updated_at});assert(f.calls.every(call=>call.headers.get('x-agentflow-tenant')==='tenant-a'&&call.headers.get('x-agentflow-scope-id')===authorizedPath.scope.scope_id));
 await editor.remove();assert.equal(editor.state.phase,'idle');assert.equal(f.calls.find(call=>call.method==='DELETE')?.url.searchParams.get('expected_updated_at'),'2026-11-19T12:02:00.123457');assert.equal(editor.state.baseline,null);editor.retire();
});
test('lost Wiki acknowledgements retain one attempt and reconcile by its known path without replay',async()=>{
 const f=fixture(),editor=createWikiEditor(f.repository,()=>{});editor.create();editor.change('path','new/page.md');editor.change('content','# New page');f.lose();await editor.save();assert.equal(editor.state.phase,'uncertain');await editor.save();assert.equal(f.calls.filter(call=>call.method==='PUT').length,1);await editor.check();assert.equal(editor.state.phase,'view');assert.equal(editor.state.baseline?.path,'new/page.md');assert.equal(f.calls.filter(call=>call.method==='PUT').length,1);assert(!Object.hasOwn(f.calls.find(call=>call.method==='PUT')!.body!,'expected_updated_at'));editor.retire();
});
test('Wiki conflicts retain edits and require explicit reconciliation against the current read version',async()=>{
 const f=fixture(),editor=createWikiEditor(f.repository,()=>{});await editor.open(initial().path);editor.edit();editor.change('content','# My edits');f.setPage({...initial(),content:'# Other writer',updated_at:'2026-11-19T12:03:00.654321'});f.fail(409);await editor.save();assert.equal(editor.state.phase,'conflict');assert.equal(editor.state.draft.content,'# My edits');assert.equal(editor.state.baseline?.content,'# Other writer');f.fail(0);await editor.useEdits();assert.equal(editor.state.phase,'view');assert.equal(f.calls.filter(call=>call.method==='PUT')[1]!.body!.expected_updated_at,'2026-11-19T12:03:00.654321');editor.retire();
});
test('a rejected Wiki edit preserves the draft and does not report an unconfirmed operation',async()=>{
 const f=fixture(),editor=createWikiEditor(f.repository,()=>{});await editor.open(initial().path);editor.edit();editor.change('content','# Rejected');f.fail(400);await editor.save();assert.equal(editor.state.phase,'edit');assert.equal(editor.state.draft.content,'# Rejected');assert.equal(editor.unresolved,false);assert.equal(editor.state.baseline?.content,initial().content);editor.retire();
});
test('changed Wiki ownership clears private values and cannot dispatch a mutation',async()=>{
 const f=fixture(),editor=createWikiEditor(f.repository,()=>{});await editor.open(initial().path);editor.edit();editor.change('content','# Private draft');f.setOwner('another-user');await editor.save();assert.equal(editor.state.phase,'retired');assert.equal(editor.state.baseline,null);assert.deepEqual(editor.state.draft,{path:'',content:''});assert.equal(f.calls.filter(call=>call.method==='PUT').length,0);
});
test('failed Wiki preflight cannot dispatch a write or mislabel the retained draft as an unknown mutation',async()=>{
 const f=fixture(),editor=createWikiEditor(f.repository,()=>{});await editor.open(initial().path);editor.edit();editor.change('content','# Still local');f.failSettings(503);await editor.save();assert.equal(editor.state.phase,'edit');assert.equal(editor.state.draft.content,'# Still local');assert.equal(editor.unresolved,false);assert.equal(f.calls.filter(call=>call.method==='PUT').length,0);editor.retire();
});
test('Wiki raw response validation prevents a manufactured missing version from becoming an edit baseline',async()=>{
 const f=fixture(),editor=createWikiEditor(f.repository,()=>{});f.setPage({...initial(),updated_at:undefined as unknown as string});await editor.open(initial().path);assert.equal(editor.state.phase,'error');assert.equal(editor.state.baseline,null);editor.edit();assert.equal(editor.state.phase,'error');assert.equal(f.calls.filter(call=>call.method==='PUT').length,0);editor.retire();
});
test('original Wiki session retirement while credentials are pending prevents every later request',async()=>{
 const f=fixture();await f.repository.read(initial().path,signal());const gate=deferred();f.hold(gate);const before=f.calls.length,pending=f.repository.save(initial(),{path:initial().path,content:'# No dispatch'},signal());retireSdkWikiSession(f.client);gate.release();await assert.rejects(pending,WikiSessionChangedError);assert.equal(f.calls.length,before);
});
test('a Wiki API authentication rejection clears private page and draft after the SDK transport handles the error',async()=>{
 const f=fixture(),editor=createWikiEditor(f.repository,()=>{});await editor.open(initial().path);editor.edit();editor.change('content','# Private draft');f.fail(401);await editor.save();assert.equal(editor.state.phase,'retired');assert.equal(editor.state.baseline,null);assert.deepEqual(editor.state.draft,{path:'',content:''});assert.equal(f.calls.filter(call=>call.method==='PUT').length,1);
});
test('retired Wiki page loads cannot publish private data and read-only loading does not trap navigation',async()=>{
 const gate=deferred();const repository:WikiRepository={key:'late',async list(){return{entries:[],nextCursor:null};},async read(){await gate.promise;return initial();},async save(){},async remove(){},retire(){}};
 const editor=createWikiEditor(repository,()=>{}),loading=editor.open(initial().path);assert.equal(editor.requiresLeaveGuard,false);editor.retire();gate.release();await loading;assert.equal(editor.state.phase,'retired');assert.equal(editor.state.baseline,null);assert.deepEqual(editor.state.draft,{path:'',content:''});
});
test('an unconfirmed Wiki deletion cannot be repeated merely because a read still finds the page',async()=>{
 let deletes=0;const repository:WikiRepository={key:'uncertain-delete',async list(){return{entries:[],nextCursor:null};},async read(){return initial();},async save(){},async remove(){deletes++;throw new WikiWriteError('uncertain');},retire(){}};
 const editor=createWikiEditor(repository,()=>{});await editor.open(initial().path);await editor.remove();await editor.check();await editor.remove();assert.equal(editor.state.phase,'uncertain');assert.equal(deletes,1);assert.equal(editor.requiresLeaveGuard,true);editor.retire();
});
test('failed conflict readback cannot relabel an earlier Wiki revision as current or overwrite from it',async()=>{
 let reads=0,writes=0;const repository:WikiRepository={key:'conflict-read-error',async list(){return{entries:[],nextCursor:null};},async read(){if(reads++)throw Error('Read unavailable');return initial();},async save(){writes++;throw new WikiWriteError('conflict');},async remove(){},retire(){}};
 const editor=createWikiEditor(repository,()=>{});await editor.open(initial().path);editor.edit();editor.change('content','# Keep draft');await editor.save();assert.equal(editor.state.phase,'conflict');assert.equal(editor.state.baseline,null);assert.equal(editor.state.draft.content,'# Keep draft');await editor.useEdits();assert.equal(writes,1);editor.retire();
});
