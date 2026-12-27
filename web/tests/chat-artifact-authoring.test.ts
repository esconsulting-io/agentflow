import {test} from 'node:test';
import assert from 'node:assert/strict';
import {createChatArtifactAuthoring} from '../src/lib/chat-artifact-authoring.ts';
import type {ArtifactAuthoringHost,ArtifactAuthoringIntent,ArtifactDraftOccurrence} from '../src/lib/artifact-authoring.ts';
import type {ScopeProvider} from '../src/lib/responses/resources/admin_scopes.ts';
const draft={kind:'a2mdx' as const,definition:'@surface draft\n@root\n<Text id="title">{{/title}}</Text>',example:'{"title":"Accepted"}'};
const occurrence=(id='first'):ArtifactDraftOccurrence=>({artifactId:id,conversationId:'conversation',attemptId:'attempt',occurrenceId:id,revision:'opaque-r1',draft,content:{untouched:true},savedType:null,finalized:false,canEdit:true,canSave:true});
const intent:ArtifactAuthoringIntent={id:'intent',contextKey:'scope',context:{provider:{id:'provider',label:'Provider'} as ScopeProvider,path:null},tenantId:'tenant',preferredAgentId:'agent',origin:'/configuration/artifacts',seed:{label:'Title',description:'Description'},prompt:'Design a reusable artifact type.'};
function fixture(overrides:Partial<ArtifactAuthoringHost>={}){
 let context='scope';const events:string[]=[],writes:unknown[]=[];
 const host:ArtifactAuthoringHost={async send(_intent,_conversation,message,publish){writes.push(message);publish({kind:'occurrence',occurrence:occurrence()});return{conversationId:'conversation'};},async read(_intent,item){return item;},async save(_intent,item,value){writes.push(value);return{status:'saved',occurrence:{...item,draft:{...value,example:'{"title":"Normalized"}'},revision:'opaque-r2'}};},async discard(_intent,item){return {...item,discarded:true,finalized:true,canEdit:false,canSave:false};},async finalize(_intent,item){events.push('finalize');return{status:'saved',type:{id:'type',name:'Name'},occurrence:{...item,finalized:true,savedType:{id:'type',name:'Name'}}};},async assign(){events.push('assign');return{status:'assigned'};},async record(){events.push('record');},async returnToArtifacts(){events.push('return');},...overrides};
 const controller=createChatArtifactAuthoring({currentContextKey:()=>context,acceptLaunch:id=>{events.push('accept:'+id);return true;},navigateToChat(){events.push('navigate');}});
 return{controller,host,events,writes,context(value:string){context=value;}};
}
const settled=async()=>{for(let i=0;i<20;i++)await Promise.resolve();};
test('accepted launch navigates once and the one-shot seed uses the original message identity',async()=>{
 const f=fixture();await f.controller.bridge.launch(intent,f.host);await f.controller.bridge.launch(intent,f.host);
 assert.deepEqual(f.events,['accept:intent','navigate']);assert.equal(f.controller.state.seedPending,true);
 assert.equal(f.controller.send(intent.prompt),true);await settled();assert.deepEqual(f.writes,[{id:intent.id,text:intent.prompt}]);assert.equal(f.controller.state.turns[0]!.occurrences.length,1);f.controller.dispose();
});
test('saving accepts normalized source and finalization chains confirmed assignment, record and return once',async()=>{
 const f=fixture();await f.controller.bridge.launch(intent,f.host);f.controller.send(intent.prompt);await settled();await f.controller.open(occurrence());
 const session=f.controller.state.session!;session.beginEditing();session.edit({example:'{"title":"Local"}'});await session.save();
 assert.equal(session.state.draft!.example,'{"title":"Normalized"}');assert.equal(f.controller.state.selected!.revision,'opaque-r2');await session.finalize();await session.finalize();
 assert.deepEqual(f.events.slice(2),['finalize','assign','record','return']);f.controller.dispose();
});
test('lost save is locked until an authoritative read, with no mutation replay',async()=>{
 let writes=0,reads=0;const f=fixture({async save(){writes++;return{status:'unknown',message:'Check the saved draft.'};},async read(_intent,item){reads++;return{...item,draft:{...draft,example:'{"title":"Recovered"}'}};}});
 await f.controller.bridge.launch(intent,f.host);f.controller.send(intent.prompt);await settled();await f.controller.open(occurrence());const session=f.controller.state.session!;session.beginEditing();session.edit({example:'{"title":"Local"}'});await session.save();assert.equal(f.controller.state.recovery,'draft');assert.equal(f.controller.contextBlocked,true);assert.equal(await f.controller.newConversation(),false);assert.equal(f.controller.state.intent,intent);await f.controller.recover();assert.equal(f.controller.state.session!.state.draft!.example,'{"title":"Recovered"}');assert.equal(f.controller.state.recovery,null);assert.equal(writes,1);assert.equal(reads,2);f.controller.dispose();
});
test('dirty occurrence switching requires Keep or Discard and retired transport cannot publish',async()=>{
 let publish:Parameters<ArtifactAuthoringHost['send']>[3]|undefined,finish:(()=>void)|undefined;const f=fixture({send:async(_intent,_id,_message,update)=>{publish=update;await new Promise<void>(resolve=>{finish=resolve;});return{conversationId:'late'};}});
 await f.controller.bridge.launch(intent,f.host);f.controller.send(intent.prompt);f.controller.stop();publish!({kind:'occurrence',occurrence:occurrence('late')});finish!();await settled();assert.equal(f.controller.state.turns[0]!.occurrences.length,0);
 await f.controller.open(occurrence());const session=f.controller.state.session!;session.beginEditing();session.edit({example:'{"title":"Local"}'});
 const declined=f.controller.open(occurrence('second'));assert.equal(f.controller.state.leaveOpen,true);f.controller.keepEditing();assert.equal(await declined,false);assert.equal(f.controller.state.selected!.artifactId,'first');
 const accepted=f.controller.open(occurrence('second'));f.controller.discardChanges();assert.equal(await accepted,true);assert.equal(f.controller.state.selected!.artifactId,'second');f.context('other');await f.controller.open(occurrence('third'));assert.equal(f.controller.state.selected!.artifactId,'second');f.controller.dispose();
});
test('a pending mutation blocks leave and a discarded response cannot remain pending',async()=>{
 let finish:(()=>void)|undefined;const f=fixture({save:async(_intent,item,value)=>{await new Promise<void>(resolve=>{finish=resolve;});return{status:'saved',occurrence:{...item,draft:value}};}});
 await f.controller.bridge.launch(intent,f.host);f.controller.send(intent.prompt);await settled();await f.controller.open(occurrence());const session=f.controller.state.session!;session.beginEditing();session.edit({example:'{"title":"Local"}'});const saving=session.save();await settled();assert.equal(f.controller.pendingWrite,true);let left=false;assert.equal(await f.controller.requestWorkspaceLeave(()=>{left=true;}),false);assert.equal(left,false);assert.equal(f.controller.state.leaveOpen,false);finish!();await saving;assert.equal(f.controller.pendingWrite,false);f.controller.dispose();
});
test('a finalized occurrence without an ID remains Saved and cannot finalize again',async()=>{
 const f=fixture();await f.controller.bridge.launch(intent,f.host);f.controller.send(intent.prompt);await settled();await f.controller.open({...occurrence(),draft:null,finalized:true});assert.equal(f.controller.state.session!.state.status,'saved');assert.equal(f.controller.state.session!.state.receipt!.resourceId,null);await f.controller.state.session!.finalize();assert.equal(f.events.includes('finalize'),false);f.controller.dispose();
});
test('malformed accepted content still permits one server finalization and confirmed follow-up',async()=>{
 const f=fixture();await f.controller.bridge.launch(intent,f.host);f.controller.send(intent.prompt);await settled();await f.controller.open({...occurrence(),draft:null});assert.equal(f.controller.state.session,null);await f.controller.finalizeMalformed();assert.equal(f.controller.state.selected!.finalized,true);assert.deepEqual(f.events.slice(2),['finalize','assign','record','return']);f.controller.dispose();
});
test('a failed authoritative recovery keeps both literal editor buffers and the unknown lock',async()=>{
 let reads=0;const f=fixture({async save(){return{status:'unknown',message:'Check saved draft.'};},async read(_intent,item){if(++reads>1)throw Error('Still unconfirmed.');return item;}});await f.controller.bridge.launch(intent,f.host);f.controller.send(intent.prompt);await settled();await f.controller.open(occurrence());const session=f.controller.state.session!;session.beginEditing();session.edit({definition:draft.definition+' ',example:'{"title":"Unconfirmed"}'});await session.save();await f.controller.recover();assert.equal(f.controller.state.session,session);assert.equal(session.state.editor!.definition,draft.definition+' ');assert.equal(session.state.editor!.example,'{"title":"Unconfirmed"}');assert.equal(f.controller.contextBlocked,true);f.controller.dispose();
});

test('shipped artifact demo creates, edits and finalizes native SDK 3 drafts',async()=>{
 const {readFileSync}=await import('node:fs');
 const {createDemoArtifactsRepository}=await import('../src/lib/demo-artifacts-repository.ts');
 const previous=Object.getOwnPropertyDescriptor(globalThis,'location');Object.defineProperty(globalThis,'location',{value:{origin:'https://demo.example.invalid'},configurable:true});
 try{
  const data=JSON.parse(readFileSync(new URL('../public/demo/artifacts.json',import.meta.url),'utf8'));
  const repository=createDemoArtifactsRepository(async()=>Response.json(data));await repository.listTypes('scope',new AbortController().signal);
  const updates:import('../src/lib/artifact-authoring.ts').ArtifactAuthoringUpdate[]=[];
  const host=repository.authoring!,request={cancelled:false};
  await host.send(intent,null,{id:'demo-message',text:intent.prompt},update=>updates.push(update),request);
  const initial=updates.find(update=>update.kind==='occurrence');assert.equal(initial?.kind,'occurrence');if(initial?.kind!=='occurrence')throw Error('Missing native draft');
  const saved=await host.save(intent,initial.occurrence,draft,request);assert.equal(saved.status,'saved');if(saved.status!=='saved')throw Error((saved as {message:string}).message);
  assert.notEqual(saved.occurrence.revision,initial.occurrence.revision);
  const finalized=await host.finalize(intent,saved.occurrence,request);assert.equal(finalized.status,'saved');if(finalized.status==='saved')assert.equal(finalized.occurrence.finalized,true);
 }finally{if(previous)Object.defineProperty(globalThis,'location',previous);else Reflect.deleteProperty(globalThis,'location');}
});
