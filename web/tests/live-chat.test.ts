import {chatMessageQueue} from '../src/lib/chat-message-queue.ts';
import {setImmediate as nextTurn} from 'node:timers/promises';
import test from 'node:test';
import assert from 'node:assert/strict';
import {createLiveChat,ChatSessionChangedError,ChatSendRejectedError,ChatTurnInFlightError,type ChatRepository,type ChatSnapshot} from '../src/lib/live-chat.ts';

const summary=(id:string)=>({id,title:id,agentId:'main',agentName:'MainAgent',canSend:true,active:false});
const snapshot=(id:string):ChatSnapshot=>({conversation:summary(id),entries:[{id:id+'-user',kind:'user',text:'Saved prompt',status:'completed'}]});
function deferred<T>(){let resolve!:(value:T)=>void,reject!:(reason:unknown)=>void;const promise=new Promise<T>((yes,no)=>{resolve=yes;reject=no;});return{promise,resolve,reject};}
function setup(overrides:Partial<ChatRepository>={}){
 let serial=0;const repository:ChatRepository={key:'session-one',async list(){return{conversations:[summary('first'),summary('second')],nextCursor:null,agent:{id:'main',name:'MainAgent'}};},async load(id){return snapshot(id);},async send(id,_text,_options,publish){publish({id:'answer',kind:'assistant',text:'Actual response',status:'completed'});return snapshot(id);},retire(){},...overrides};
 const chat=createLiveChat(repository,()=>{},()=>`local-${++serial}`);return{chat,repository};
}
test('live Chat loads server history and retains each conversation draft while switching',async()=>{
 const {chat}=setup();await chat.load();assert.deepEqual(chat.state.conversations.map(x=>x.id),['first','second']);assert.equal(chat.active?.entries[0]?.text,'Saved prompt');
 chat.setDraft('Unsent first');await chat.open('second');chat.setDraft('Unsent second');await chat.open('first');assert.equal(chat.active?.draft,'Unsent first');assert.equal(chat.active?.entries.length,1);
 const fresh=chat.newConversation();assert.equal(chat.active?.id,fresh);assert.equal(chat.active?.entries.length,0);assert.equal(chat.active?.persisted,false);chat.dispose();
});
test('saved-chat search uses the current query and ignores a scan completed after clear',async()=>{
 const stale=deferred<ReturnType<typeof summary>[]>(),fresh=deferred<ReturnType<typeof summary>[]>();
 const searches:AbortSignal[]=[];
 const {chat}=setup({listSavedConversations(signal){searches.push(signal);return searches.length===1?stale.promise:fresh.promise;}});
 await chat.load();
 chat.setDraft('Keep the current draft');
 const cancelled=chat.searchConversations('Older');
 chat.searchConversations('');
 assert.equal(searches[0]?.aborted,true);
 stale.resolve([summary('Older chat from cancelled search')]);
 await cancelled;
 assert.deepEqual(chat.visibleConversations().map(item=>item.id),['first','second']);
 const pending=chat.searchConversations('projects');
 chat.searchConversations('  OLDER  ');
 assert.equal(searches.length,2);
 fresh.resolve([summary('Older research'),summary('Projects')]);
 await pending;
 assert.deepEqual(chat.visibleConversations().map(item=>item.id),['Older research']);
 assert.equal(chat.active?.draft,'Keep the current draft');
 chat.newConversation();
 assert.equal(chat.searchQuery,'');
 assert.equal(chat.visibleConversations()[0]?.id,'local-1');
 chat.dispose();
});
test('late history belongs to its originating conversation and never replaces the selected one',async()=>{
 const read=deferred<ChatSnapshot>(),{chat}=setup({load:async id=>id==='second'?read.promise:snapshot(id)});await chat.load();const pending=chat.open('second');const fresh=chat.newConversation();read.resolve(snapshot('second'));await pending;assert.equal(chat.active?.id,fresh);assert.equal(chat.active?.entries.length,0);await chat.open('second');assert.equal(chat.active?.entries[0]?.text,'Saved prompt');chat.dispose();
});
test('a lost send outcome blocks another send until authoritative history is checked',async()=>{
 let writes=0;const {chat}=setup({async send(){writes++;throw Error('Lost response');}});await chat.load();chat.setDraft('Keep my next draft');await chat.send('Hello');assert.equal(chat.active?.uncertain,true);assert.equal(await chat.send('Must not duplicate'),false);assert.equal(writes,1);chat.setDraft('Newer local draft');await chat.recover();assert.equal(chat.active?.uncertain,false);assert.equal(chat.active?.draft,'Newer local draft');assert.equal(writes,1);chat.dispose();
});
test('Stop requests backend cancellation and keeps other conversations drafts independent',async()=>{
 const complete=deferred<ChatSnapshot>();let stopped=false;const {chat}=setup({async send(id,_text,_options,publish,control){control(async()=>{stopped=true;complete.resolve(snapshot(id));});publish({id:'running',kind:'assistant',text:'Partial answer',status:'pending'});return complete.promise;}});await chat.load();const pending=chat.send('Work');await Promise.resolve();await chat.open('second');chat.setDraft('Another draft');await chat.open('first');await chat.stop();await pending;assert.equal(stopped,true);assert.equal(chat.active?.busy,false);await chat.open('second');assert.equal(chat.active?.draft,'Another draft');chat.dispose();
});
test('retiring a workspace rejects late stream updates and invokes no further writes',async()=>{
 const done=deferred<ChatSnapshot>();let publish!:(entry:ChatSnapshot['entries'][number])=>void;const {chat}=setup({async send(_id,_text,_options,emit){publish=emit;return done.promise;}});await chat.load();const pending=chat.send('Hello');await Promise.resolve();chat.dispose();publish({id:'late',kind:'assistant',text:'Wrong workspace',status:'completed'});done.resolve(snapshot('first'));await pending;assert.equal(chat.active?.entries.some(x=>x.id==='late'),false);
});
test('leaving does not cancel a running response or discard drafts without confirmation',async()=>{
 const complete=deferred<ChatSnapshot>();let cancelled=false,navigated=false;
 const {chat}=setup({async send(_id,_text,_options,_publish,control){control(async()=>{cancelled=true;});return complete.promise;}});
 await chat.load();const sending=chat.send('Work');
 chat.setDraft('Keep this for later');
 chat.requestWorkspaceLeave(()=>{navigated=true;chat.dispose();});
 assert.equal(chat.state.leaveOpen,true);
 assert.equal(navigated,false);
 await chat.discardChanges();
 assert.equal(navigated,true);
 assert.equal(cancelled,false);
 complete.resolve(snapshot('first'));await sending;
});
test('explicit Stop can receive its control after the workspace has closed',async()=>{
 const complete=deferred<ChatSnapshot>();
 let register!:(stop:()=>Promise<void>)=>void;
 let sendSignal!:AbortSignal;
 const {chat}=setup({async send(_id,_text,options,_publish,control){register=control;sendSignal=options.signal;return complete.promise;}});
 await chat.load();const sending=chat.send('Work');
 const stopping=chat.stop();
 chat.requestWorkspaceLeave(()=>chat.dispose());
 assert.equal(sendSignal.aborted,false);
 let cancelled=false;
 register(async()=>{cancelled=true;complete.resolve(snapshot('first'));});
 await stopping;await sending;
 assert.equal(cancelled,true);
});
test('a changed authenticated actor removes all previous conversation content and drafts',async()=>{
 let expired=false;const {chat}=setup({async load(id){if(expired)throw new ChatSessionChangedError();return snapshot(id);}});await chat.load();chat.setDraft('Private unsent draft');expired=true;await chat.recover();assert.equal(chat.active,null);assert.equal(chat.state.conversations.length,0);assert.equal(chat.conversations.size,0);assert.match(chat.state.error,/session changed/);chat.dispose();
});
test('a definite send rejection restores its draft without creating a phantom user turn',async()=>{
 const {chat}=setup({async send(){throw new ChatSendRejectedError();}});await chat.load();const before=chat.active!.entries.length;await chat.send('Correct this draft');assert.equal(chat.active?.uncertain,false);assert.equal(chat.active?.draft,'Correct this draft');assert.equal(chat.active?.entries.length,before);chat.dispose();
});
test('natural stream completion cannot enable another send while backend Stop is still pending',async()=>{
 const complete=deferred<ChatSnapshot>(),acknowledged=deferred<void>();let writes=0;
 const {chat}=setup({async send(_id,_text,_options,_publish,control){writes++;control(()=>acknowledged.promise);return complete.promise;}});
 await chat.load();const sending=chat.send('First message');await Promise.resolve();const stopping=chat.stop();complete.resolve(snapshot('first'));await sending;
 chat.setDraft('Next message');assert.equal(chat.active?.busy,false);assert.equal(chat.active?.stopping,true);assert.equal(await chat.send('Next message'),false);assert.equal(chat.active?.draft,'Next message');assert.equal(writes,1);
 acknowledged.resolve();await stopping;assert.equal(chat.active?.stopping,false);chat.dispose();
});
test('closing an artifact prevents its late read from reopening the panel',async()=>{
 const result=deferred<import('../src/lib/live-chat.ts').ChatArtifact>(),ref={id:'report',type:'report',title:'Report',state:'ready' as const};
 const {chat}=setup({async load(id){return{...snapshot(id),entries:[{id:'answer',kind:'assistant',text:'Ready',status:'completed',artifacts:[ref]}]};},artifact:async()=>result.promise});await chat.load();const opening=chat.openArtifact(ref);assert.equal(chat.active?.artifact?.status,'loading');chat.closeArtifact();result.resolve({id:'report',type:'report',title:'Guide',content:{content:'Ready'},generating:false});await opening;assert.equal(chat.active?.artifact,null);chat.dispose();
});
test('known saved activity remains send-blocked while read-only viewing can leave normally',async()=>{
 const {chat}=setup({async load(id){return{...snapshot(id),conversation:{...summary(id),active:true,canSend:false}};}});await chat.load();assert.equal(chat.active?.uncertain,false);assert.equal(await chat.send('Not permitted'),false);let left=false;chat.requestWorkspaceLeave(()=>{left=true;});assert.equal(left,true);chat.dispose();
});

test('queueing before a new chat is saved leaves the follow-up in the composer', async () => {
 const first=deferred<ChatSnapshot>();
 const {chat}=setup({queueScope:()=> 'test-user',async send(){return first.promise;}});
 try{
  await chat.load();
  const localId=chat.newConversation();
  const sending=chat.send('Create the chat');
  chat.setDraft('Include the approval dates');
  await chat.submit('Include the approval dates',{},()=>chat.setDraft(''),()=>{});
  assert.equal(chat.active?.draft,'Include the approval dates');
  assert.deepEqual(chat.active?.queue,[]);
  assert.equal(chat.requiresLeaveGuard,true);
  first.resolve(snapshot(localId));
  await sending;
 }finally{
  chat.dispose();
 }
});

test('Send now keeps the draft and the waiting queue when cancellation is unconfirmed', async () => {
 const first = deferred<ChatSnapshot>();
 const messages: string[] = [];
 const {chat} = setup({async send(_id, text, _options, _publish, control) {
  messages.push(text);
  control(async () => {
   const failure = new Error('Cancellation was not confirmed');
   first.reject(failure);
   throw failure;
  });
  return first.promise;
 }});
 try {
  await chat.load();
  const sending = chat.send('First response');
  await chat.submit('Include the approval dates', {}, () => {}, () => {});
  chat.setDraft('Start with the delivery risks');
  await chat.submit('Start with the delivery risks', {}, () => chat.setDraft(''), () => {}, true);
  await sending;
  assert.deepEqual(messages, ['First response']);
  assert.equal(chat.active?.draft, 'Start with the delivery risks');
  assert.equal(chat.active?.uncertain, true);
  assert.deepEqual(chat.active?.queue.map(({text, paused}) => ({text, paused})), [
   {text: 'Include the approval dates', paused: false},
  ]);
 } finally {
  chat.dispose();
 }
});

test('a rejected queued prompt remains paused and explicit Replay resubmits its original request ID', async () => {
 const first = deferred<ChatSnapshot>();
 const attempts: string[] = [];
 const {chat} = setup({async send(id, text, options) {
  if (text === 'First response') return first.promise;
  attempts.push(options.messageId);
  if (attempts.length === 1) throw new ChatSendRejectedError();
  options.onAccepted?.();
  return snapshot(id);
 }});
 try {
  await chat.load();
  const sending = chat.send('First response');
  await chat.submit('Include the approval dates', {}, () => {}, () => {});
  first.resolve(snapshot('first'));
  await sending;
  await nextTurn();
  const queued = chat.active?.queue[0];
  assert.equal(queued?.text, 'Include the approval dates');
  assert.equal(queued?.paused, true);
  assert.equal(attempts.length, 1);
  await chat.replayQueued(queued!.id);
  assert.deepEqual(attempts, [queued!.id, queued!.id]);
  assert.deepEqual(chat.active?.queue, []);
 } finally {
  chat.dispose();
 }
});

test('a waiting tab takes over queue dispatch when the other tab releases the lock', async t => {
 const saved = new Map<string, string>();
 const storage = { getItem: (key: string) => saved.get(key) ?? null, setItem: (key: string, value: string) => {
  saved.set(key, value);
  Object.defineProperty(storage, key, { value, configurable:true, enumerable:true });
 }, removeItem: (key: string) => { saved.delete(key); Reflect.deleteProperty(storage,key); } };
 const previousStorage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
 const previousLocks = Object.getOwnPropertyDescriptor(navigator, 'locks');
 Object.defineProperty(globalThis, 'localStorage', {value:storage, configurable:true});
 const released = deferred<void>();
 Object.defineProperty(navigator, 'locks', { configurable:true,value:{
  async request(_name:string, options:{ifAvailable?:boolean}, action:(lock:object|null)=>Promise<void>) {
   if (options.ifAvailable) return action(null);
   await released.promise;
   return action({});
  }
 }});
 t.after(() => {
  if(previousStorage)Object.defineProperty(globalThis, 'localStorage', previousStorage);
  else Reflect.deleteProperty(globalThis, 'localStorage');
  if(previousLocks)Object.defineProperty(navigator, 'locks', previousLocks);
  else Reflect.deleteProperty(navigator, 'locks');
 });
 const stored = chatMessageQueue('test-user', 'first');
 stored.save({id:'remaining', text:'Include the handoff notes', createdAt:Date.now(), paused:false, agent:{id:'main',name:'MainAgent'}});
 const attempted:string[]=[];
 const {chat} = setup({queueScope:()=> 'test-user', async send(id, _text, options) {
  attempted.push(options.messageId);
  options.onAccepted?.();
  return snapshot(id);
 }});
 try {
  await chat.load();
  assert.deepEqual(attempted, []);
  released.resolve();
  await nextTurn();
  assert.deepEqual(attempted, ['remaining']);
  assert.deepEqual(stored.load(), []);
 } finally {
  chat.dispose();
 }
});

test('Stop in another tab keeps a queued message paused after an in-flight conflict', async t => {
 const storedValues = new Map<string,string>();
 const storage = {
  getItem: (key:string) => storedValues.get(key)??null,
  setItem(key:string,value:string) {
   storedValues.set(key,value);
   Object.defineProperty(storage,key,{value,configurable:true,enumerable:true});
  },
  removeItem(key:string) {
   storedValues.delete(key);
   Reflect.deleteProperty(storage,key);
  },
 };
 const previousStorage=Object.getOwnPropertyDescriptor(globalThis,'localStorage');
 Object.defineProperty(globalThis,'localStorage',{value:storage,configurable:true});
 t.after(()=>{
  if(previousStorage)Object.defineProperty(globalThis,'localStorage',previousStorage);
  else Reflect.deleteProperty(globalThis,'localStorage');
 });
 const queue=chatMessageQueue('shared-user','first');
 const messageId='follow-up';
 queue.save({id:messageId,text:'Include the approval dates',createdAt:Date.now(),paused:false,agent:{id:'main',name:'MainAgent'}});
 const dispatched=deferred<void>(),release=deferred<void>();
 const {chat:first}=setup({queueScope:()=> 'shared-user',async send() {
  dispatched.resolve();
  await release.promise;
  throw new ChatTurnInFlightError();
 }});
 const {chat:second}=setup({
  queueScope:()=> 'shared-user',
  async load(id){return {...snapshot(id),conversation:{...summary(id),active:true,savedReply:{phase:'working',runId:'existing-run'}}};},
  async cancel(id){return snapshot(id);},
 });
 try{
  await first.load();
  await dispatched.promise;
  await second.load();
  await second.stop();
  release.resolve();
  await nextTurn();
  assert.deepEqual(queue.load().map(item=>[item.id,item.paused]),[[messageId,true]]);
  assert.equal(first.active?.queue[0]?.paused,true);
 }finally{
  release.resolve();
  first.dispose();
  second.dispose();
 }
});

test('repeated in-flight conflicts without a visible run pause automatic writes for Replay', async t => {
 t.mock.timers.enable({apis:['setTimeout']});
 let writes=0;
 const {chat}=setup({async send() {
  writes++;
  throw new ChatTurnInFlightError();
 }});
 try {
  await chat.load();
  await chat.submit('Add a launch checklist', {}, () => {}, () => {});
  for(let attempt=0;attempt<5;attempt++){
   t.mock.timers.tick(1000);
   await nextTurn();
  }
  assert.equal(chat.active?.queue[0]?.paused,true);
  const pausedWrites=writes;
  t.mock.timers.tick(10000);
  await nextTurn();
  assert.equal(writes,pausedWrites);
  await chat.replayQueued(chat.active!.queue[0]!.id);
  assert.equal(writes,pausedWrites+1);
 } finally {
  chat.dispose();
 }
});
