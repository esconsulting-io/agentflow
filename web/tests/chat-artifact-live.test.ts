import test from 'node:test';
import assert from 'node:assert/strict';
import {createLiveChat} from '../src/lib/live-chat.ts';
import type {ChatRepository,ChatEntry,ChatSnapshot,ChatSummary,ChatArtifactRef} from '../src/lib/live-chat.ts';
test('an open authorized artifact receives same-conversation live content and a retained final refresh',async()=>{
 const summary={id:'conversation',title:'Saved',agentId:'main',agentName:'Main',canSend:true,active:false},ref={id:'report',type:'report',title:'Before',state:'partial' as const};
 let publish!:(entry:ChatEntry)=>void,finish!:(value:ChatSnapshot)=>void,reads=0;
 const repository:ChatRepository={key:'artifact-live',retire(){},async list(){return{conversations:[summary],nextCursor:null,agent:{id:'main',name:'Main'}};},async load(){return{conversation:summary,entries:[{id:'report-entry',kind:'assistant',text:'',status:'pending',artifacts:[ref]}]};},async artifact(){reads++;return{id:'report',type:'report',title:reads===1?'Before':'Final title',content:{content:reads===1?'Initial section':'Saved final report'},generating:reads===1};},async send(_id,_text,_options,updates){publish=updates;return new Promise(resolve=>{finish=resolve;});}};
 const chat=createLiveChat(repository,()=>{},()=> 'new-message');await chat.load();await chat.openArtifact(ref);const selected=chat.active!.artifact!;const sending=chat.send('Expand the report');
 const update=(conversationId:string,content:string,seq:number)=>publish({id:'report-entry',kind:'assistant',text:'',status:'pending',artifacts:[{...ref,title:'Live title',update:{conversationId,content:{content},seq}}]});
 try{update('conversation','New streamed section',1);assert.deepEqual(selected.value?.content,{content:'New streamed section'});update('foreign','Unrelated body',2);assert.deepEqual(selected.value?.content,{content:'New streamed section'});update('conversation','Stale body',0);assert.deepEqual(selected.value?.content,{content:'New streamed section'});finish({conversation:summary,entries:[{id:'report-entry',kind:'assistant',text:'',status:'completed',artifacts:[{...ref,state:'ready'}]}]});await sending;await new Promise<void>(resolve=>setImmediate(resolve));assert.equal(chat.active?.artifact,selected);assert.equal(selected.ref.state,'ready');assert.deepEqual(selected.value?.content,{content:'Saved final report'});assert.equal(reads,2);}finally{chat.dispose();}
});

test('a ready marker settles the open artifact even when its payload sequence has already been applied', async () => {
 const summary:ChatSummary={id:'conversation',title:'Review',agentId:'main',agentName:'Main',canSend:true,active:false};
 const pending:ChatArtifactRef={id:'report',type:'report',title:'Forecast',state:'partial',
  update:{conversationId:'conversation',content:{content:'Streamed forecast'},seq:1}};
 const entry:ChatEntry={id:'report-entry',kind:'assistant',text:'',status:'pending',artifacts:[pending]};
 const earlier:ChatEntry={...entry,id:'earlier-report',status:'failed',artifacts:[{...pending,state:'error',update:undefined}]};
 let publish!:(entry:ChatEntry)=>void, finish!:(snapshot:ChatSnapshot)=>void;
 const repository:ChatRepository={
  key:'artifact-lifecycle',retire(){},
  async list(){return{conversations:[summary],nextCursor:null,agent:{id:'main',name:'Main'}};},
  async load(){return{conversation:summary,entries:[earlier,entry]};},
  async artifact(){return{id:'report',type:'report',title:'Forecast',content:{content:'Earlier forecast'},generating:true};},
  async send(_id,_text,_options,updates){publish=updates;return new Promise(resolve=>{finish=resolve;});},
 };
 const chat=createLiveChat(repository,()=>{},()=> 'new-message');
 await chat.load();
 const sending=chat.send('Check the latest forecast');
 try{
  publish(entry);
  await chat.openArtifact(pending);
  const selection=chat.active?.artifact;
  assert.deepEqual(selection?.value?.content,{content:'Streamed forecast'});
  publish({...entry,artifacts:[{...pending,state:'ready'}]});
  assert.equal(selection?.ref.state,'ready');
  assert.equal(selection?.value?.generating,false);
  assert.deepEqual(selection?.value?.content,{content:'Streamed forecast'});
 }finally{
  finish({conversation:summary,entries:[entry]});
  await sending;
  chat.dispose();
 }
});

test('reconnect preserves newer card and inspector metadata while accepting reply changes', async () => {
 const summary:ChatSummary={id:'conversation',title:'Review',agentId:'main',agentName:'Main',canSend:true,active:false};
 const initial:ChatArtifactRef={id:'report',type:'report',title:'Report',state:'partial'};
 const entry:ChatEntry={id:'report-entry',kind:'assistant',text:'Forecast',status:'pending',artifacts:[initial]};
 let publish!:(entry:ChatEntry)=>void, reconnect!:(snapshot:ChatSnapshot)=>void, finish!:(snapshot:ChatSnapshot)=>void;
 const repository:ChatRepository={
  key:'artifact-recovery',retire(){},
  async list(){return{conversations:[summary],nextCursor:null,agent:{id:'main',name:'Main'}};},
  async load(){return{conversation:summary,entries:[entry]};},
  async artifact(){return{id:'report',type:'report',title:'Report',content:{content:'Initial body'},generating:true};},
  async send(_id,_text,_options,updates,_control,replace){
   publish=updates;reconnect=replace!;return new Promise(resolve=>{finish=resolve;});
  },
 };
 const chat=createLiveChat(repository,()=>{},()=> 'new-message');
 await chat.load();
 await chat.openArtifact(initial);
 const sending=chat.send('Check the forecast');
 const metadata=(seq:number|null,title:string,statusLabel:string):ChatArtifactRef=>({
  ...initial,title,statusLabel,update:{conversationId:'conversation',content:{content:title},seq},
 });
 const snapshot=(ref:ChatArtifactRef,text:string,active=true):ChatSnapshot=>({
  conversation:{...summary,active},entries:[{...entry,text,status:active?'pending':'completed',artifacts:[ref]}],
 });
 const current=metadata(9,'Launch forecast','Reviewing forecast');
 try {
  publish({...entry,artifacts:[current]});
  reconnect(snapshot(metadata(null,'Old outline','Writing outline'),'Calendar confirmed.'));
  const row=chat.active?.entries.find(item=>item.id===entry.id);
  assert.equal(row?.text,'Calendar confirmed.');
  assert.deepEqual([row?.artifacts?.[0]?.title,row?.artifacts?.[0]?.statusLabel],['Launch forecast','Reviewing forecast']);
  assert.deepEqual(chat.active?.artifact?.value?.content,{content:'Launch forecast'});

  const beforeMarker={...metadata(10,'Pilot report','Checking sources'),id:'pilot-report'};
  publish({...entry,artifacts:[current,beforeMarker]});
  reconnect(snapshot(current,'The pilot starts on Tuesday.'));
  assert.equal(chat.active?.entries[0]?.text,'The pilot starts on Tuesday.');
  assert.equal(chat.active?.entries[0]?.artifacts?.find(ref=>ref.id==='pilot-report')?.title,'Pilot report');

  reconnect(snapshot({...metadata(6,'Old forecast','Preparing forecast'),state:'ready'},'Calendar confirmed.',false));
  assert.equal(chat.active?.entries[0]?.artifacts?.some(ref=>ref.id==='pilot-report'),false);
  assert.equal(chat.active?.entries[0]?.artifacts?.[0]?.title,'Launch forecast');
  assert.equal(chat.active?.artifact?.value?.generating,false);

  reconnect(snapshot({...metadata(10,'Confirmed forecast','Ready for review'),state:'ready'},'Calendar confirmed.',false));
  assert.equal(chat.active?.entries[0]?.artifacts?.[0]?.title,'Confirmed forecast');
  assert.equal(chat.active?.artifact?.value?.title,'Confirmed forecast');
 } finally {
  finish(snapshot({...current,state:'ready'},'Calendar confirmed.',false));
  await sending;
  chat.dispose();
 }
});

test('rechecking an active conversation keeps the streamed artifact body until generation settles', async () => {
 const summary:ChatSummary={id:'conversation',title:'Review',agentId:'main',agentName:'Main',canSend:true,active:true};
 const ref:ChatArtifactRef={id:'report',type:'report',title:'Live forecast',state:'partial',resultSeq:9,
  update:{conversationId:'conversation',content:{content:'Live section'},seq:9}};
 const entry:ChatEntry={id:'report-entry',kind:'assistant',text:'Forecast',status:'pending',artifacts:[ref]};
 let settled=false;
 const repository:ChatRepository={
  key:'artifact-read-recovery',retire(){},
  async list(){return{conversations:[summary],nextCursor:null,agent:{id:'main',name:'Main'}};},
  async load(){
   const saved=settled?{...ref,title:'Final forecast',state:'ready' as const,resultSeq:undefined,update:undefined}:ref;
   return {conversation:{...summary,active:!settled},entries:[{...entry,status:settled?'completed':'pending',artifacts:[saved]}]};
  },
  async artifact(){return{id:'report',type:'report',title:settled?'Final forecast':'Old forecast',
   content:{content:settled?'Final section':'Old section'},generating:!settled};},
  async send(){throw Error('Unexpected send');},
 };
 const chat=createLiveChat(repository,()=>{});
 try {
  await chat.load();
  await chat.openArtifact(ref);
  await chat.retry();
  await new Promise<void>(resolve=>setImmediate(resolve));
  assert.equal(chat.active?.artifact?.value?.title,'Live forecast');
  assert.deepEqual(chat.active?.artifact?.value?.content,{content:'Live section'});

  settled=true;
  await chat.retry();
  await new Promise<void>(resolve=>setImmediate(resolve));
  assert.equal(chat.active?.artifact?.value?.title,'Final forecast');
  assert.deepEqual(chat.active?.artifact?.value?.content,{content:'Final section'});
 }finally{chat.dispose();}
});
