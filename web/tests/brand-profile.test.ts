import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {brandProfileErrors,brandProfileSchema,brandProfileDefault,parseBrandProfileValues} from '../src/lib/brand-profile-schema.ts';
import {createSdkBrandProfileRepository} from '../src/lib/sdk-brand-profile.ts';
import {createBrandProfile,type BrandProfileWriteError} from '../src/lib/brand-profile.ts';
import {retireSdkBrandSession} from '../src/lib/sdk-brand-assets.ts';
import {brandProfileWire,emptyBrandProfileWire} from './fixtures/brand-profile.ts';
function fixture(){
 const state={profile:brandProfileWire() as Record<string,unknown>,website:'https://example.org' as string|null,owner:'user-a',status:200,readStatus:200,assetStatus:200,lose:false,malformed:false,missingSingleton:false};const calls:{path:string;method:string;body:Record<string,unknown>;headers:Headers}[]=[];
 const fetcher:typeof fetch=async(input,init)=>{const request=new Request(input,init),path=new URL(request.url).pathname,method=request.method,body=request.body?await request.json():{};calls.push({path,method,body,headers:request.headers});
  if(path.endsWith('/settings'))return Response.json({settings:{},user_id:state.owner,tenant_name:'tenant-a'});
  if(path.endsWith('/brand-assets'))return Response.json({website_url:state.website,favicon_url:null,logo_url:'https://example.org/logo.svg',icon_url:null},{status:state.assetStatus});
  if(method!=='GET'){if(state.status!==200)return Response.json({detail:'Fixture rejection'},{status:state.status});if(path.endsWith('/reset'))state.profile=structuredClone(emptyBrandProfileWire);else if(path.endsWith('/regenerate'))state.profile={...state.profile,company_name:'Generated fixture company',overview:'Generated fixture overview'};else Object.assign(state.profile,body);if(state.missingSingleton)state.profile={...structuredClone(emptyBrandProfileWire),updated_at:null};if(state.lose)throw Error('Lost profile acknowledgment');return Response.json(state.profile);}
  if(state.readStatus!==200)return Response.json({detail:'Read failed'},{status:state.readStatus});return Response.json(state.malformed?{company_name:'Incomplete'}:state.profile);
 };
 const client=fixtureSession({endpoint:'https://brand-profile.test',extra_headers:{'x-agentflow-tenant':'tenant-a','X-AgentFlow-Scope-Id':'ambient-product'},strategy:{headers:async()=>({Authorization:'Bearer fictitious-profile-owner'}),refresh:async()=>{throw Error('Unexpected refresh');}} });
 return{state,calls,client,repository:createSdkBrandProfileRepository({client,session:client,fetch:fetcher})};
}
const signal=()=>new AbortController().signal;
test('Brand an unavailable website read does not block independent profile editing or invent a regeneration prerequisite',async()=>{
 const f=fixture(),c=createBrandProfile(f.repository,()=>{});f.state.assetStatus=503;await c.load();assert.equal(c.state.baseline?.values.company_name,'Fictitious Company');assert.equal(c.state.baseline?.websiteKnown,false);c.edit('company_name','Independent profile edit');await c.save();assert.equal(c.state.phase,'ready');assert.equal(c.state.draft!.company_name,'Independent profile edit');await c.replace('regenerate');assert.equal(f.calls.filter(call=>call.method==='POST').length,0);c.retire();f.repository.retire();
});
test('Brand Core singleton fallback without a persisted update version cannot confirm a reset as saved',async()=>{
 const f=fixture();f.state.missingSingleton=true;f.state.profile={...structuredClone(emptyBrandProfileWire),updated_at:null};const c=createBrandProfile(f.repository,()=>{});await c.load();await c.replace('reset');assert.equal(c.state.phase,'uncertain');await c.check();assert.equal(c.state.phase,'uncertain');assert.equal(f.calls.filter(call=>call.method==='POST').length,1);c.retire();f.repository.retire();
});
test('Brand profile schema accepts actual empty Core defaults and enforces nested hex, blend, weight and numeric bounds',()=>{
 const valid=parseBrandProfileValues(emptyBrandProfileWire);assert.equal(brandProfileErrors(valid).length,0);assert.deepEqual(brandProfileDefault(brandProfileSchema.fields!.design_tokens!),{...emptyBrandProfileWire.design_tokens,website_images:[],website_samples:[]});
 assert(brandProfileErrors({...valid,colors:[{role:'accent',name:'Unknown field',hex:'#123456',constructor:'unexpected'}]}).length>0);
 for(const [key,value] of [['colors',[{role:'accent',name:'Invalid',hex:'#abc'}]],['color_blends',[{name:'Invalid',stops:[{name:'Only',hex:'#123456'}]}]],['typography',[{role:'primary',family:'Inter',weights:[]}]],['design_tokens',{radius_px:[257],spacing_px:[],shadow_tokens:[]}],['hierarchy',[{level:'h1',family:'Inter',weight:'500',size_px:401}]]])assert(brandProfileErrors({...valid,[String(key)]:value}).length>0,String(key));
});
test('Brand profile saves sparse SDK fields with canonical scope stripping, raw microseconds and independent readback',async()=>{
 const f=fixture(),before=await f.repository.read(signal()),after={...before.values,company_name:'Changed company'};assert.equal(before.version,'2026-11-19T15:00:00.123456');const saved=await f.repository.save(before,after,signal());assert.equal(saved.values.company_name,'Changed company');assert.deepEqual(f.calls.find(c=>c.method==='PUT')!.body,{company_name:'Changed company'});assert(f.calls.every(c=>!c.headers.has('X-AgentFlow-Scope-Id')));assert.equal(f.calls.filter(c=>c.path.endsWith('/brand-profile')&&c.method==='GET').length,3);f.repository.retire();
});
test('Brand profile stale field conflict rebases untouched fields and preserves independent draft intent',async()=>{
 const f=fixture(),c=createBrandProfile(f.repository,()=>{});await c.load();c.edit('company_name','My company');f.state.profile.company_name='Concurrent company';f.state.profile.overview='Concurrent untouched overview';await c.save();assert.equal(c.state.phase,'conflict');assert.equal(c.state.draft!.company_name,'My company');assert.equal(c.state.draft!.overview,'Concurrent untouched overview');assert.equal(f.calls.filter(c=>c.method==='PUT').length,0);await c.save();assert.deepEqual(f.calls.find(c=>c.method==='PUT')!.body,{company_name:'My company'});c.retire();f.repository.retire();
});
test('Brand profile lost save acknowledgment checks edited values without replay',async()=>{
 const f=fixture(),c=createBrandProfile(f.repository,()=>{});await c.load();c.edit('overview','Applied once');f.state.lose=true;await c.save();assert.equal(c.state.phase,'uncertain');await c.save();await c.check();assert.equal(c.state.phase,'ready');assert.equal(c.state.baseline?.values.overview,'Applied once');assert.equal(f.calls.filter(c=>c.method==='PUT').length,1);c.retire();f.repository.retire();
});
test('Brand regeneration without an acknowledgment cannot be attributed from a changed profile; explicit adoption is read-only',async()=>{
 const f=fixture(),c=createBrandProfile(f.repository,()=>{});await c.load();c.edit('overview','Retained local profile draft');f.state.lose=true;await c.replace('regenerate');assert.equal(c.state.phase,'uncertain');await c.check();assert.equal(c.state.phase,'uncertain');assert.equal(c.state.current?.values.company_name,'Generated fixture company');assert.equal(c.state.draft!.overview,'Retained local profile draft');await c.replace('regenerate');assert.equal(f.calls.filter(c=>c.method==='POST').length,1);await c.adoptCurrent();assert.equal(c.state.phase,'ready');assert.equal(c.state.draft!.company_name,'Generated fixture company');assert.equal(f.calls.filter(c=>c.method==='POST').length,1);c.retire();f.repository.retire();
});
test('Brand profile reset confirms actual Core defaults without writing or clearing separate asset URLs',async()=>{
 const f=fixture(),before=await f.repository.read(signal()),saved=await f.repository.replace('reset',before,signal());assert.equal(saved.values.company_name,null);assert.deepEqual(saved.values.design_tokens,{radius_px:[],spacing_px:[],shadow_tokens:[],website_images:[],website_samples:[]});assert.equal(f.state.website,'https://example.org');assert(!f.calls.some(c=>c.path.endsWith('/brand-assets')&&c.method!=='GET'));f.repository.retire();
});
test('Brand regeneration requires the exact saved website and rejects a changed website before dispatch',async()=>{
 const f=fixture(),before=await f.repository.read(signal());f.state.website='https://changed.example.org';await assert.rejects(f.repository.replace('regenerate',before,signal()),(e:BrandProfileWriteError)=>e.kind==='conflict');assert.equal(f.calls.filter(c=>c.method==='POST').length,0);f.repository.retire();
});
test('Brand profile missing raw fields never become SDK defaults and an original owner/session retirement clears draft state',async()=>{
 const f=fixture();f.state.malformed=true;await assert.rejects(f.repository.read(signal()));f.state.malformed=false;const c=createBrandProfile(f.repository,()=>{});await c.load();c.edit('overview','Private original draft');f.state.owner='other-user';await c.save();assert.equal(c.state.phase,'retired');assert.equal(c.state.draft,null);assert(!f.calls.some(c=>c.method==='PUT'));f.repository.retire();
 const g=fixture(),d=createBrandProfile(g.repository,()=>{});await d.load();d.edit('overview','Private original draft');retireSdkBrandSession(g.client);await d.save();assert.equal(d.state.phase,'retired');assert.equal(d.state.draft,null);g.repository.retire();
});
