import { test } from 'node:test';
import assert from 'node:assert/strict';
import { effectScope, shallowRef } from 'vue';
import { parseMentionDetail, parseMentionSearchOptions, type MentionsRepository, type MentionSearchOption } from '../src/lib/mentions-repository.ts';
import { canTestMentionSearch, useMentionSearch, type MentionSearchTarget } from '../src/lib/mentions-search.ts';
import { createDemoMentionsRepository } from '../src/lib/demo-mentions-repository.ts';
import { buildMentionDraft, buildMentionSaveInput } from '../src/lib/mentions-draft.ts';
const raw=()=>({id:'definition-A',key:'priority',label:'Priority',description:'Saved',trigger:'@',provider_key:'static',is_enabled:true,source_config:{options:[{id:'option-A',name:'Alpha',subtitle:'First'},{id:'option-B',name:'Beta'}]},display_config:{},drawer_config:{kind:'none'},hover_config:{},enrichment_config:{}});
function deferred<T>(){let resolve!:(value:T)=>void;let reject!:(error:Error)=>void;const promise=new Promise<T>((done,fail)=>{resolve=done;reject=fail;});return{promise,resolve,reject};}
function setup(search: NonNullable<MentionsRepository['search']>){
 const record=parseMentionDetail(raw(),'definition-A'),providers=[{key:'static',label:'Manual choices'}];
 const repository:MentionsRepository={mode:'preview',contextKey:'tenant-A/product-P',async host(){return{state:'ready',canManageTenant:true};},async list(){return[];},async providers(){return providers;},async retrieve(){return structuredClone(record);},search};
 const target=shallowRef<MentionSearchTarget|null>({repository,record,providers}),scope=effectScope();
 const controller=scope.run(()=>useMentionSearch(()=>target.value))!;return{repository,record,providers,target,scope,controller};
}
test('search options preserve distinct safe text identities, trim optional subtitles and reject ambiguous malformed rows',()=>{
 const input=[{id:'option-17',name:'<img>名前',subtitle:'  Extra  ',metadata:{untrusted:true}},{id:'option-29',name:'Same name',subtitle:null}];
 assert.deepEqual(parseMentionSearchOptions(input),[{id:'option-17',name:'<img>名前',subtitle:'Extra'},{id:'option-29',name:'Same name'}]);
 for(const bad of [null,{},[{id:'',name:'A'}],[{id:'a',name:''}],[{id:'a',name:'A',subtitle:7}],[{id:'a',name:'A'},{id:'a',name:'B'}]])assert.throws(()=>parseMentionSearchOptions(bad));
});
test('eligibility requires callback, saved enabled and matching provider without explicit search false',()=>{
 const record=parseMentionDetail(raw(),'definition-A');assert.equal(canTestMentionSearch(record,[{key:'static',label:'Manual'}],true),true);
 assert.equal(canTestMentionSearch(record,[{key:'static',label:'Manual',genericSearchAvailable:true}],true),true);
 assert.equal(canTestMentionSearch(record,[{key:'static',label:'Manual',genericSearchAvailable:false}],true),false);
 assert.equal(canTestMentionSearch(record,[],true),false);assert.equal(canTestMentionSearch({...record,enabled:false},[{key:'static',label:'Manual'}],true),false);assert.equal(canTestMentionSearch(record,[{key:'static',label:'Manual'}],false),false);
});
test('typing stays local; submitted query and saved ID/limit are captured independently of later draft edits',async()=>{
 const pending=deferred<MentionSearchOption[]>(),calls:unknown[]=[];const s=setup(async(id,query,options)=>{calls.push([id,query,options.limit]);return pending.promise;});
 s.controller.setQuery('  café & <x>  ');assert.equal(calls.length,0);const run=s.controller.run();assert.equal(s.controller.view.phase,'loading');s.controller.setQuery('new draft query');
 const options=[{id:'different-option-id',name:'Authoritative option'}];pending.resolve(options);await run;options[0]!.name='External change';assert.deepEqual(calls,[['definition-A','  café & <x>  ',5]]);assert.equal(s.controller.view.query,'new draft query');assert.equal(s.controller.view.submitted?.query,'  café & <x>  ');assert.equal(s.controller.view.submitted?.contextKey,'tenant-A/product-P');assert.equal(s.controller.view.options[0]?.name,'Authoritative option');s.scope.stop();
});
test('newest overlapping search owns both results and completion/error state even if transport ignores abort',async()=>{
 const a=deferred<MentionSearchOption[]>(),b=deferred<MentionSearchOption[]>();const signals:AbortSignal[]=[];const s=setup((_id,q,_options,signal)=>{signals.push(signal);return q==='alpha'?a.promise:b.promise;});
 s.controller.setQuery('alpha');const first=s.controller.run();s.controller.setQuery('beta');const second=s.controller.run();assert.equal(signals[0]?.aborted,true);b.resolve([{id:'b',name:'Beta'}]);await second;a.reject(new Error('Old alpha failure'));await first;assert.equal(s.controller.view.phase,'results');assert.equal(s.controller.view.submitted?.query,'beta');assert.deepEqual(s.controller.view.options,[{id:'b',name:'Beta'}]);assert.equal(s.controller.view.error,'');s.scope.stop();
});
test('same-ID replacement/context/type/eligibility changes invalidate pending state before late replies',async()=>{
 for(const change of ['repository','context','type','eligibility']){
  const pending=deferred<MentionSearchOption[]>(),s=setup(()=>pending.promise);s.controller.setQuery('old');const run=s.controller.run();const old=s.target.value!;
  s.target.value=change==='repository'?{...old,repository:{...old.repository}}:change==='context'?{...old,repository:{...old.repository,contextKey:'tenant-B'}}:change==='type'?{...old,record:{...old.record,id:'definition-B',key:'other'}}:{...old,record:{...old.record,enabled:false}};
  assert.equal(s.controller.view.phase,'idle');assert.equal(s.controller.view.query,'');pending.resolve([{id:'old',name:'Old result'}]);await run;assert.deepEqual(s.controller.view.options,[]);s.scope.stop();
 }
});
test('scope disposal aborts a pending query and cannot repopulate its retired state',async()=>{
 let signal:AbortSignal|undefined;const pending=deferred<MentionSearchOption[]>(),s=setup((_id,_q,_o,value)=>{signal=value;return pending.promise;});const run=s.controller.run();s.scope.stop();assert.equal(signal?.aborted,true);pending.resolve([{id:'old',name:'Late'}]);await run;assert.equal(s.controller.view.phase,'idle');assert.deepEqual(s.controller.view.options,[]);
});
test('failed requests differ from successful empty and retry uses current query',async()=>{
 let fail=true;const queries:string[]=[];const s=setup(async(_id,q)=>{queries.push(q);if(fail)throw new Error('Provider failure');return[];});s.controller.setQuery('first');await s.controller.run();assert.equal(s.controller.view.phase,'error');assert.match(s.controller.view.error,/Couldn’t search/);s.controller.setQuery('current');fail=false;await s.controller.run();assert.equal(s.controller.view.phase,'empty');assert.equal(s.controller.view.error,'');assert.deepEqual(queries,['first','current']);s.scope.stop();
});
test('preview search reads explicit transport options with ID/raw query/limit5 and never falls back on malformed or failed responses',async()=>{
 const urls:URL[]=[];let response:unknown={search:[{id:'external',name:'External',subtitle:' Trim '}]},status=200;
 const fetcher=(async(input:RequestInfo|URL)=>{const url=new URL(String(input),'http://preview.test');urls.push(url);return url.searchParams.get('view')==='host'?Response.json({host:{state:'ready',canManageTenant:false,canSearch:true}}):Response.json(response,{status});}) as typeof fetch;
 const repo=createDemoMentionsRepository('search-transport',fetcher);await repo.host(new AbortController().signal);assert.deepEqual(await repo.search!('definition-A','  raw & café  ',{limit:5},new AbortController().signal),[{id:'external',name:'External',subtitle:'Trim'}]);const url=urls.at(-1)!;assert.equal(url.searchParams.get('id'),'definition-A');assert.equal(url.searchParams.get('query'),'  raw & café  ');assert.equal(url.searchParams.get('limit'),'5');assert.equal(url.searchParams.get('context'),'search-transport');response={search:{invalid:true}};await assert.rejects(repo.search!('definition-A','',{limit:5},new AbortController().signal));status=503;await assert.rejects(repo.search!('definition-A','',{limit:5},new AbortController().signal));
});
test('manual preview searches confirmed saved options, not a local mention draft',async()=>{
 const fixture={host:{state:'ready',canManageTenant:true,canUpdate:true,canSearch:true},mention_types:[raw()],providers:[{key:'static',label:'Manual choices'}],details:{'definition-A':raw()}};
 const fetcher=(async()=>Response.json(structuredClone(fixture))) as typeof fetch,repo=createDemoMentionsRepository('manual-search-'+crypto.randomUUID(),fetcher),signal=()=>new AbortController().signal;await repo.host(signal());const saved=await repo.retrieve('definition-A',{includeSourceConfig:true},signal()),draft=buildMentionDraft(saved);draft.choices[0]!.name='Changed local option';assert.equal((await repo.search!('definition-A','Alpha',{limit:5},signal()))[0]?.name,'Alpha');assert.deepEqual(await repo.search!('definition-A','Changed',{limit:5},signal()),[]);await repo.update!({id:'definition-A',key:'priority',operationId:'op'},buildMentionSaveInput(draft),signal());assert.equal((await repo.search!('definition-A','Changed',{limit:5},signal()))[0]?.name,'Changed local option');
});
