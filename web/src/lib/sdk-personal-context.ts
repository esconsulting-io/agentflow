import type {WorkspaceSession} from './core-session.ts';
import { hasSessionAuthorization } from "./local-session.ts";
import { coreSession } from "./core-session.ts";
import { getSettingsApiV1SettingsGet, updateSettingsApiV1SettingsPatch, type SettingsPatch } from '@es-agentflow/sdk';
import {personalFields,personalPatch,PersonalWriteError,PersonalSessionError} from './personal-context.ts';
import type {PersonalRepository,PersonalValues} from './personal-context';
const retired=new WeakSet<WorkspaceSession>();
let serial=0;
export function retireSdkPersonalSession(session:WorkspaceSession){retired.add(session);}
const record=(value:unknown):value is Record<string,unknown>=>Boolean(value)&&typeof value==='object'&&!Array.isArray(value);
const text=(value:unknown):value is string=>typeof value==='string'&&Boolean(value.trim())&&value===value.trim();
export function createSdkPersonalRepository(options:{client:WorkspaceSession;session?:WorkspaceSession;fetch?:typeof fetch}):PersonalRepository{
 const session=options.session??options.client,tenant=new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant');
 let live=true,owner:string|null=null;
 function active(signal:AbortSignal){signal.throwIfAborted();if(!live||retired.has(session)||retired.has(options.client))throw new PersonalSessionError('rejected');}
 async function operation(signal:AbortSignal){
  active(signal);const headers=new Headers(await options.client.auth.headers());active(signal);
  if(!hasSessionAuthorization(options.client, headers))throw new PersonalSessionError('rejected');
  const extra_headers=Object.fromEntries(Object.entries(options.client.transport.extra_headers).filter(([key])=>!key.toLowerCase().startsWith('x-agentflow-scope-')));
  if(new Headers(extra_headers).get('x-agentflow-tenant')!==tenant)throw Error('The selected tenant changed.');
  let dispatched=false,rejected=false;
  const requestHeaders = new Headers(extra_headers);
  headers.forEach((value, key) => requestHeaders.set(key, value));
  const request = coreSession(options.client.endpoint, requestHeaders, options.client.transport.timeout,
    signal, async request => {
      active(signal);
      const writing = request.method === 'PATCH';
      if (writing) dispatched = true;
      const response = await (options.fetch ?? fetch)(request);
      if (writing && response.status >= 400 && response.status < 500 && ![408,409,429].includes(response.status)) rejected = true;
      if (response.status === 401) { live = false; throw new PersonalSessionError('rejected'); }
      active(signal);
      return response;
    });
  async function read() { return verify((await getSettingsApiV1SettingsGet(request())).data); }
  async function update(settings: SettingsPatch) {
    return verify((await updateSettingsApiV1SettingsPatch({ ...request(), body: { settings } })).data);
  }
  function verify(raw:unknown):PersonalValues{
   active(signal);
   if(!record(raw)||!text(raw.user_id)||!text(raw.tenant_name)||!record(raw.settings)||!record(raw.settings.personalization))throw Error('Personal context ownership could not be verified.');
   const next=JSON.stringify([raw.tenant_name,raw.user_id]);if(tenant!==null&&raw.tenant_name!==tenant||owner!==null&&next!==owner){live=false;throw new PersonalSessionError('rejected');}owner=next;
   const values=raw.settings.personalization;
   return Object.fromEntries(personalFields.map(key=>{const value=key in values?values[key]:values[key==='about_user'?'aboutUser':key];if(typeof value!=='string')throw Error('Personal context values could not be verified.');return[key,value];})) as PersonalValues;
  }
  return {read,update,get uncertain(){return dispatched&&!rejected;}};
 }
 return {key:'personal-live-'+ ++serial,retire(){live=false;},
  async read(signal){try{const op=await operation(signal);return await op.read();}catch(error){if(!live)throw new PersonalSessionError('rejected');throw error;}},
  async write(before,after,signal){
   let op:Awaited<ReturnType<typeof operation>>|null=null;
   try{
    if(!owner)throw new PersonalWriteError('rejected');op=await operation(signal);const saved=await op.read(),patch=personalPatch(before,after);
    if(Object.keys(patch).some(key=>saved[key as keyof PersonalValues]!==before[key as keyof PersonalValues]))throw new PersonalWriteError('conflict',saved);
    if(!Object.keys(patch).length)return saved;
    const { about_user, ...fields } = patch;
    await op.update({ personalization: { ...fields, ...(about_user === undefined ? {} : {aboutUser: about_user}) } });
    const confirmed=await op.read();
    if(Object.keys(patch).some(key=>confirmed[key as keyof PersonalValues]!==after[key as keyof PersonalValues]))throw new PersonalWriteError('uncertain');
    return confirmed;
   }catch(error){if(error instanceof PersonalSessionError||!live)throw new PersonalSessionError(op?.uncertain?'uncertain':'rejected');if(error instanceof PersonalWriteError)throw error;throw new PersonalWriteError(op?.uncertain?'uncertain':'rejected');}
  },
 };
}
