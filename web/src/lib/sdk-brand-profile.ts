import type {WorkspaceSession} from './core-session.ts';
import { hasSessionAuthorization } from "./local-session.ts";
import {
 getSettingsApiV1SettingsGet, getBrandProfileEndpointApiV1BrandProfileGet,
 getTenantBrandAssetsApiV1TenantBrandAssetsGet, putBrandProfileEndpointApiV1BrandProfilePut,
 resetBrandProfileEndpointApiV1BrandProfileResetPost, regenerateBrandProfileEndpointApiV1BrandProfileRegeneratePost,
} from '@es-agentflow/sdk';
import {coreSession} from './core-session.ts';
import {BrandSessionError} from './brand-assets.ts';
import {isSdkBrandSessionRetired} from './sdk-brand-assets.ts';
import {brandProfileDefault,brandProfileFields,brandProfilePatch,brandProfileRecord,brandProfileSchema,parseBrandProfileValues,sameBrandProfileValue,type BrandProfileValues} from './brand-profile-schema.ts';
import {BrandProfileWriteError,type BrandProfileDocument,type BrandProfileRepository,type MediaChange} from './brand-profile.ts';
export function createSdkBrandProfileRepository(options:{client:WorkspaceSession;session:WorkspaceSession;fetch?:typeof fetch}):BrandProfileRepository{
 const tenant=new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant'),lifetime=new AbortController();let live=true,owner:string|null=null;
 function retire(){live=false;lifetime.abort();}
 function active(signal:AbortSignal){if(!live||isSdkBrandSessionRetired(options.session)||isSdkBrandSessionRetired(options.client))throw new BrandSessionError();signal.throwIfAborted();}
 async function operation(signal:AbortSignal){
  active(signal);const headers=new Headers(await options.client.auth.headers());active(signal);if(!hasSessionAuthorization(options.client, headers))throw new BrandSessionError();
  const extra_headers=Object.fromEntries(Object.entries(options.client.transport.extra_headers).filter(([key])=>!key.toLowerCase().startsWith('x-agentflow-scope-')));if(new Headers(extra_headers).get('x-agentflow-tenant')!==tenant){retire();throw new BrandSessionError();}
  let dispatched=false,rejection:'rejected'|'forbidden'|null=null;
  const boundHeaders=new Headers(extra_headers);
  headers.forEach((value,key)=>boundHeaders.set(key,value));
  const request=coreSession(options.client.endpoint,boundHeaders,options.client.transport.timeout,
   AbortSignal.any([signal,lifetime.signal]),async request=>{
    active(signal);
    const writing=request.method!=='GET';
    if(writing)dispatched=true;
    const response=await(options.fetch??fetch)(request,{cache:'no-store'});
    if(response.status===401){retire();throw new BrandSessionError();}
    if(writing&&[400,403,409,413,415,422].includes(response.status))rejection=response.status===403?'forbidden':'rejected';
    active(signal);return response;
   });
  const {data:settings}=await getSettingsApiV1SettingsGet(request());active(signal);if(!brandProfileRecord(settings)||typeof settings.user_id!=='string'||!settings.user_id||typeof settings.tenant_name!=='string'||!settings.tenant_name)throw Error('Profile ownership could not be verified.');const identity=JSON.stringify([settings.tenant_name,settings.user_id]);if(tenant!==null&&settings.tenant_name!==tenant||owner!==null&&identity!==owner){retire();throw new BrandSessionError();}owner=identity;
  let website:string|null=null,websiteKnown=false;
  function document(value:unknown):BrandProfileDocument{
   active(signal);
   if(!brandProfileRecord(value)||!('updated_at' in value)||value.updated_at!==null&&
      (typeof value.updated_at!=='string'||!Number.isFinite(Date.parse(value.updated_at))))throw Error('Invalid profile version.');
   return {values:parseBrandProfileValues(value),version:value.updated_at,website,websiteKnown};
  }
  async function read(){
   const [profile,assets]=await Promise.allSettled([
    getBrandProfileEndpointApiV1BrandProfileGet(request()),
    getTenantBrandAssetsApiV1TenantBrandAssetsGet(request()),
   ]);
   active(signal);
   if(profile.status==='rejected')throw profile.reason;
   if(assets.status==='rejected'&&assets.reason instanceof BrandSessionError)throw assets.reason;
   const url=assets.status==='fulfilled'?assets.value.data?.website_url:undefined;
   websiteKnown=url===null||typeof url==='string';
   website=typeof url==='string'?url:null;
   return document(profile.value.data);
  }
  return {
   read,
   async media(change?:MediaChange){
    const base = options.client.endpoint + '/api/v1/brand-media';
    const send = async (path:string, init:RequestInit={})=>{
     active(signal);
     const response=await (options.fetch??fetch)(base+path,{...init,headers:boundHeaders,cache:'no-store',redirect:'error',signal:request().signal});
     if(response.status===401){retire();throw new BrandSessionError();}
     active(signal);
     if(!response.ok)throw Error('Brand image request failed.');
     return response;
    };
    if(change && 'file' in change){
     const body = new FormData();
     body.append('file',change.file);
     await send('/'+encodeURIComponent(change.kind),{method:'POST',body});
    }else if(change){
     await send('/'+change.remove.split('/').map(encodeURIComponent).join('/'),{method:'DELETE'});
    }
    const rows:unknown=await (await send('')).json();
    active(signal);
    if(!Array.isArray(rows)||!rows.every(row=>typeof row==='string' && /^[a-z]+\/[a-f0-9]{64}-[^/]+$/.test(row)))throw Error('Invalid brand media.');
    return rows;
   },
   async update(body:Partial<BrandProfileValues>){document((await putBrandProfileEndpointApiV1BrandProfilePut({...request(),body})).data);},
   async reset(){document((await resetBrandProfileEndpointApiV1BrandProfileResetPost(request())).data);},
   async regenerate(){return document((await regenerateBrandProfileEndpointApiV1BrandProfileRegeneratePost(request())).data);},
   get outcome(){return rejection??(dispatched?'uncertain':'rejected');},
  };
 }
 type Operation=Awaited<ReturnType<typeof operation>>;
 async function perform(before:BrandProfileDocument,signal:AbortSignal,kind:'save'|'reset'|'regenerate',after?:BrandProfileValues){
  let op:Operation|null=null,expected:BrandProfileValues|undefined,keys:readonly (typeof brandProfileFields[number])[]=[];
  try{
   if(!owner)throw new BrandProfileWriteError('rejected');op=await operation(signal);const current=await op.read(),patch=after?brandProfilePatch(before.values,after):null;keys=patch?Object.keys(patch) as typeof brandProfileFields[number][]:brandProfileFields;
   if(keys.some(key=>!sameBrandProfileValue(current.values[key],before.values[key]))||kind==='regenerate'&&(current.website!==before.website||current.websiteKnown!==before.websiteKnown))throw new BrandProfileWriteError('conflict',current);
   if(kind==='save'){expected=after!;if(!Object.keys(patch!).length)return current;await op.update(patch!);}
   else if(kind==='reset'){expected=parseBrandProfileValues(brandProfileDefault(brandProfileSchema));await op.reset();}
   else{if(!current.websiteKnown||!current.website)throw new BrandProfileWriteError('rejected');const generated=await op.regenerate();expected=generated.values;}
   active(signal);const confirmed=await op.read();if(confirmed.version===null||keys.some(key=>!sameBrandProfileValue(confirmed.values[key],expected![key])))throw new BrandProfileWriteError('uncertain',confirmed,expected);return confirmed;
  }catch(error){active(signal);if(error instanceof BrandProfileWriteError)throw error;throw new BrandProfileWriteError(op?.outcome??'rejected',undefined,expected);}
 }
 return{key:crypto.randomUUID(),retire,async media(signal,change){return (await operation(signal)).media(change);},async read(signal){try{return await(await operation(signal)).read();}catch(error){active(signal);throw error;}},save:(before,after,signal)=>perform(before,signal,'save',parseBrandProfileValues(after)),replace:(kind,before,signal)=>perform(before,signal,kind)};
}
