import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkChatRepository} from '../src/lib/sdk-chat-repository.ts';
import type {ChatEntry} from '../src/lib/live-chat.ts';
import {sdkChatApi,savedChatId} from './fixtures/sdk-chat-api.ts';
import {rootId} from './fixtures/sdk-agents-api.ts';
function setup(){const wire=sdkChatApi(),client=fixtureSession({endpoint:'https://sdk.example.invalid',strategy:{headers:async()=>({Authorization:'Bearer fixture-token'}),refresh:async()=>{}},extra_headers:{'x-agentflow-tenant':wire.base.identity.tenant} });return{wire,repository:createSdkChatRepository({client,session:client,context:{provider:wire.base.core.scopeProviders[0]!,path:null},fetch:wire.fetcher}),signal:new AbortController().signal};}
test('saved Chat honors hidden calls and trace phases without hiding public text from the same root',async()=>{
 const {wire,repository,signal}=setup();wire.messages.get(savedChatId)!.push(
  {id:'hidden-root-start',role:'assistant',part_type:'agent_call',call_id:'root',root_call_id:'root',content:'Hidden bookkeeping',display_metadata:{show_in_timeline:false}},
  {id:'hidden-tool',role:'tool',part_type:'tool_call',call_id:'private',parent_call_id:'root',content:'Hidden tool body',display_metadata:{show_in_timeline:false}},
  {id:'hidden-child',role:'assistant',call_id:'private-child',parent_call_id:'private',content:'Hidden child body'},
  {id:'hidden-phase',role:'assistant',part_type:'phase',call_id:'phase',content:'Hidden trace phase'},
  {id:'public-answer',role:'assistant',call_id:'root',root_call_id:'root',content:'Public answer'},
 );try{await repository.list(signal);const entries=(await repository.load(savedChatId,signal)).entries;assert(entries.some(row=>row.text==='Public answer'));assert.equal(entries.some(row=>row.text.startsWith('Hidden')),false);}finally{repository.retire();}
});
test('live Chat honors a hidden call subtree while keeping later root answer deltas visible',async()=>{
 const {wire,repository,signal}=setup();wire.answer('Public answer');wire.events([
  {type:'start',call_id:'root',root_call_id:'root',seq:1,content:{role:'agent',name:'MainAgent'},metadata:{show_in_timeline:false}},
  {type:'start',call_id:'private',parent_call_id:'root',root_call_id:'root',seq:2,content:{role:'tool',name:'internal'},metadata:{show_in_timeline:false}},
  {type:'start',call_id:'private-child',parent_call_id:'private',root_call_id:'root',seq:3,content:{role:'sub_agent',name:'InternalAgent'}},
  {type:'delta',call_id:'private-child',parent_call_id:'private',root_call_id:'root',seq:4,content:'Hidden child body'},
  {type:'delta',call_id:'root',root_call_id:'root',seq:5,content:'Public answer'},
  {type:'end',call_id:'root',root_call_id:'root',seq:6,content:{role:'agent',result:'Public answer'}},
 ]);const updates:ChatEntry[]=[];try{await repository.list(signal);await repository.send(savedChatId,'Read',{messageId:'visibility-message',agentId:rootId,create:false,signal},entry=>updates.push(entry),()=>{});assert(updates.some(row=>row.text==='Public answer'));assert.equal(updates.some(row=>row.id==='private'||row.id==='private-child'),false);}finally{repository.retire();}
});
