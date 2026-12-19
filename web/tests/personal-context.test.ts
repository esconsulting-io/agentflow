import test from 'node:test';
import assert from 'node:assert/strict';
import {createPersonalContext,PersonalWriteError,personalPatch} from '../src/lib/personal-context.ts';
import type {PersonalRepository,PersonalValues} from '../src/lib/personal-context.ts';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkPersonalRepository,retireSdkPersonalSession} from '../src/lib/sdk-personal-context.ts';
const initial=():PersonalValues=>({nickname:'Fictitious Alex',role:'Designer',location:'Toronto',about_user:'Examples help.'});
function deferred(){let resolve!:()=>void;const promise=new Promise<void>(r=>resolve=r);return{promise,resolve};}
const tick=()=>new Promise<void>(resolve=>setTimeout(resolve,15));
function fixture(){
 let saved=initial(),failure:PersonalWriteError|null=null,hold:ReturnType<typeof deferred>|null=null;
 const writes:{before:PersonalValues;after:PersonalValues}[]=[];
 const repository:PersonalRepository={key:'fixture',async read(){return {...saved};},async write(before,after){writes.push({before:{...before},after:{...after}});if(hold)await hold.promise;if(failure)throw failure;saved={...saved,...personalPatch(before,after)};return {...saved};},retire(){}};
 const controller=createPersonalContext(repository,()=>{});
 return{controller,writes,setFailure(value:PersonalWriteError|null){failure=value;},setHold(value:ReturnType<typeof deferred>|null){hold=value;},setSaved(value:Partial<PersonalValues>){saved={...saved,...value};}};
}
test('explicit personal saves preserve newer edits as a draft until the next save', async () => {
 const f = fixture();
 await f.controller.load();
 f.controller.edit('nickname', 'First');
 f.controller.edit('role', 'Updated role');
 assert.equal(f.writes.length, 0);

 const gate = deferred();
 f.setHold(gate);
 const saving = f.controller.save();
 assert.equal(f.writes.length, 1);
 assert.deepEqual(personalPatch(f.writes[0].before, f.writes[0].after), { nickname: 'First', role: 'Updated role' });
 f.controller.edit('nickname', 'Newer');
 await f.controller.save();
 f.setHold(null);
 gate.resolve();
 await saving;
 assert.equal(f.controller.state.draft.nickname, 'Newer');
 assert.equal(f.controller.state.baseline?.nickname, 'First');
 assert.equal(f.controller.dirty, true);
 assert.equal(f.writes.length, 1);

 await f.controller.save();
 assert.deepEqual(personalPatch(f.writes[1].before, f.writes[1].after), { nickname: 'Newer' });
 assert.equal(f.controller.dirty, false);
 f.controller.retire();
});

test('an uncertain save blocks saving and clearing until readback confirms the result', async () => {
 const f = fixture();
 await f.controller.load();
 f.setFailure(new PersonalWriteError('uncertain'));
 f.controller.edit('nickname', 'Accepted');
 await f.controller.save();
 assert.equal(f.controller.state.phase, 'uncertain');
 f.controller.edit('role', 'New role');
 await f.controller.clear();
 await f.controller.save();
 assert.equal(f.controller.state.draft.role, 'New role');
 assert.equal(f.writes.length, 1);

 f.setFailure(null);
 f.setSaved({ nickname: 'Accepted', location: 'Other city' });
 await f.controller.check();
 assert.equal(f.writes.length, 1);
 await f.controller.save();
 assert.deepEqual(personalPatch(f.writes[1].before, f.writes[1].after), { role: 'New role' });
 assert.equal(f.controller.state.draft.location, 'Other city');
 f.controller.retire();
});

test('readback clears uncertainty when later edits already match saved values', async () => {
 const f = fixture();
 await f.controller.load();
 f.controller.edit('nickname', 'New name');
 f.setFailure(new PersonalWriteError('uncertain'));
 await f.controller.save();

 f.controller.edit('nickname', initial().nickname);
 await f.controller.check();

 assert.equal(f.controller.state.phase, 'ready');
 assert.equal(f.controller.state.message, '');
 assert.equal(f.controller.dirty, false);
 assert.equal(f.writes.length, 1);
});

test('a concurrent change that already matches the draft needs no conflict recovery', async () => {
 const f = fixture();
 await f.controller.load();
 const nickname = 'New name';
 f.controller.edit('nickname', nickname);
 f.setFailure(new PersonalWriteError('conflict', { ...initial(), nickname }));
 await f.controller.save();

 assert.equal(f.controller.state.phase, 'ready');
 assert.equal(f.controller.state.message, '');
 assert.equal(f.controller.state.baseline?.nickname, nickname);
 assert.equal(f.controller.dirty, false);
});

test('a conflicting read retains edits until an explicit decision and preserves unrelated saved fields', async () => {
 const f = fixture();
 await f.controller.load();
 f.setSaved({ nickname: 'Other saved name', location: 'Other city' });
 f.setFailure(new PersonalWriteError('conflict', { ...initial(), nickname: 'Other saved name', location: 'Other city' }));
 f.controller.edit('nickname', 'My edit');
 await f.controller.save();
 assert.equal(f.controller.state.phase, 'conflict');
 assert.equal(f.controller.state.draft.nickname, 'My edit');

 f.setFailure(null);
 await f.controller.save();
 assert.deepEqual(personalPatch(f.writes[1].before, f.writes[1].after), { nickname: 'My edit' });
 assert.equal(f.controller.state.draft.location, 'Other city');
 f.controller.retire();
});
test('retiring the page ignores a late load without retiring the reusable repository',async()=>{
 const gate=deferred();let retired=0,notifications=0;
 const repository:PersonalRepository={key:'late-fixture',async read(){await gate.promise;return initial();},async write(){throw Error('Unexpected write');},retire(){retired++;}};
 const controller=createPersonalContext(repository,()=>notifications++),loading=controller.load();controller.retire();const count=notifications;gate.resolve();await loading;assert.equal(controller.state.phase,'retired');assert.equal(notifications,count);assert.equal(retired,0);
});
function wire(){
 let saved=initial(),user='user-a',tenant='tenant-a',failure=0,lose=false,hold:ReturnType<typeof deferred>|null=null;
 const writes:unknown[]=[],headers:Headers[]=[];
 const fetcher:typeof fetch=async(input,init)=>{const request=new Request(input,init);
  headers.push(request.headers);if(hold)await hold.promise;
  if(request.method==='PATCH'){
   const body=await request.clone().json();writes.push(body);
   if(failure)return Response.json({error:{message:'Rejected',code:'test'}},{status:failure});
   saved={...saved,...body.settings.personalization,about_user:body.settings.personalization.aboutUser??saved.about_user};if(lose)throw Error('Lost response');
  }
  return Response.json({settings:{personalization:saved},user_id:user,tenant_name:tenant});
 };
 const client=fixtureSession({endpoint:'https://personal.test',strategy:{headers:async()=>({authorization:'Bearer fictitious-personal-owner'}),refresh:async()=>{throw Error('Unexpected refresh');}},extra_headers:{'x-agentflow-tenant':'tenant-a','X-AgentFlow-Scope-Id':'irrelevant'} });
 const repository=createSdkPersonalRepository({client,fetch:fetcher});
 return{client,repository,writes,headers,setUser(v:string){user=v;},setTenant(v:string){tenant=v;},fail(v:number){failure=v;},lose(){lose=true;},hold(v:ReturnType<typeof deferred>){hold=v;}};
}
const signal=()=>new AbortController().signal;
test('personal SDK patches only edited fields with fixed identity headers and independent readback',async()=>{
 const f=wire(),before=await f.repository.read(signal());await f.repository.write(before,{...before,about_user:'New context'},signal());
 assert.deepEqual(f.writes,[{settings:{personalization:{aboutUser:'New context'}}}]);assert.equal(f.headers.length,4);assert(f.headers.every(h=>h.get('authorization')==='Bearer fictitious-personal-owner'&&h.get('x-agentflow-tenant')==='tenant-a'&&!h.has('x-agentflow-scope-id')));
});
test('personal SDK refuses an owner or selected-tenant mismatch before a write',async()=>{
 for(const field of ['user','tenant']){const f=wire(),before=await f.repository.read(signal());if(field==='user')f.setUser('other');else f.setTenant('other');await assert.rejects(f.repository.write(before,{...before,nickname:'New'},signal()),e=>e instanceof PersonalWriteError&&e.kind==='rejected');assert.equal(f.writes.length,0);}
});
test('personal SDK retirement during asynchronous authority read prevents dispatch',async()=>{
 const f=wire(),before=await f.repository.read(signal()),gate=deferred();f.hold(gate);const writing=f.repository.write(before,{...before,nickname:'New'},signal());await tick();retireSdkPersonalSession(f.client);gate.resolve();await assert.rejects(writing);assert.equal(f.writes.length,0);
});
test('lost personal save acknowledgments are uncertain and the SDK does not retry',async()=>{
 const f=wire(),before=await f.repository.read(signal());f.lose();await assert.rejects(f.repository.write(before,{...before,nickname:'New'},signal()),e=>e instanceof PersonalWriteError&&e.kind==='uncertain');assert.equal(f.writes.length,1);assert.equal((await f.repository.read(signal())).nickname,'New');
});
test('definite personal write rejection remains distinguishable from unknown outcome',async()=>{
 const f=wire(),before=await f.repository.read(signal());f.fail(400);await assert.rejects(f.repository.write(before,{...before,nickname:'New'},signal()),e=>e instanceof PersonalWriteError&&e.kind==='rejected');assert.equal(f.writes.length,1);
});
test('authentication rejection removes personal values instead of showing the former owner draft',async()=>{
 const f=wire(),controller=createPersonalContext(f.repository,()=>{});await controller.load();f.fail(401);controller.edit('nickname','Private former-owner draft');await controller.save();
 assert.equal(controller.state.phase,'retired');assert.equal(controller.state.baseline,null);assert.deepEqual(controller.state.draft,{nickname:'',role:'',location:'',about_user:''});assert.equal(f.writes.length,1);controller.retire();
});
