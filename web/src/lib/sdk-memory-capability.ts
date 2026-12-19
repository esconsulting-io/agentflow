import type {WorkspaceSession} from './core-session.ts';
import { hasSessionAuthorization } from "./local-session.ts";
import { coreSession } from "./core-session.ts";
import { getSettingsApiV1SettingsGet, updateSettingsApiV1SettingsPatch, type SettingsPatch } from '@es-agentflow/sdk';
import {MemoryCapabilitySessionError,MemoryCapabilityWriteError,type MemoryCapabilityRepository} from './memory-capability.ts';
const retiredSessions=new WeakSet<WorkspaceSession>();
export function retireSdkMemoryCapabilitySession(session:WorkspaceSession){retiredSessions.add(session);}
const record=(v:unknown):v is Record<string,unknown>=>Boolean(v)&&typeof v==='object'&&!Array.isArray(v);
export function createSdkMemoryCapabilityRepository(options:{client:WorkspaceSession;session:WorkspaceSession;fetch?:typeof fetch}):MemoryCapabilityRepository{
 const tenant=new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant'),lifetime=new AbortController();let live=true,owner:string|null=null,retirementError=new MemoryCapabilitySessionError();
 function active(signal:AbortSignal){signal.throwIfAborted();if(!live)throw retirementError;if(retiredSessions.has(options.session)||retiredSessions.has(options.client))throw new MemoryCapabilitySessionError();}
 function retire(error=new MemoryCapabilitySessionError()){live=false;retirementError=error;lifetime.abort();}
 async function operation(signal:AbortSignal){
  active(signal);const auth=new Headers(await options.client.auth.headers());active(signal);
  if(!hasSessionAuthorization(options.client, auth)){retire();throw new MemoryCapabilitySessionError();}
  const extra_headers=Object.fromEntries(Object.entries(options.client.transport.extra_headers).filter(([key])=>!key.toLowerCase().startsWith('x-agentflow-scope-')));
  if(new Headers(extra_headers).get('x-agentflow-tenant')!==tenant){retire();throw new MemoryCapabilitySessionError();}
  let dispatched=false,rejected=false;
  const requestHeaders = new Headers(extra_headers);
  auth.forEach((value, key) => requestHeaders.set(key, value));
  const request = coreSession(options.client.endpoint, requestHeaders, options.client.transport.timeout,
    AbortSignal.any([signal, lifetime.signal]), async request => {
      active(signal);
      const writing = request.method === 'PATCH';
      if (writing) dispatched = true;
      const response = await (options.fetch ?? fetch)(request, {cache: 'no-store'});
      if (writing && response.status >= 400 && response.status < 500 && ![408,429].includes(response.status)) rejected = true;
      if (response.status === 401 || response.status === 403) { retire(); throw new MemoryCapabilitySessionError(); }
      active(signal);
      return response;
    });
  async function read() { return verify((await getSettingsApiV1SettingsGet(request())).data); }
  async function update(settings: SettingsPatch) {
    return verify((await updateSettingsApiV1SettingsPatch({ ...request(), body: { settings } })).data);
  }
  function verify(raw:unknown){active(signal);if(!record(raw)||!record(raw.settings)||!record(raw.settings.capabilities)||typeof raw.settings.capabilities.memoryEnabled!=='boolean'||typeof raw.tenant_name!=='string'||!raw.tenant_name)throw Error('Invalid memory capability response.');
   if(raw.user_id===null){retire(new MemoryCapabilitySessionError('shared'));throw retirementError;}
   if(typeof raw.user_id!=='string'||!raw.user_id||tenant!==null&&raw.tenant_name!==tenant){retire();throw new MemoryCapabilitySessionError();}
   const identity=JSON.stringify([raw.tenant_name,raw.user_id]);if(owner!==null&&owner!==identity){retire();throw new MemoryCapabilitySessionError();}owner=identity;return raw.settings.capabilities.memoryEnabled;
  }
  return{read,update,get uncertain(){return dispatched&&!rejected;}};
 }
 return{key:crypto.randomUUID(),retire,
  async read(signal){const op=await operation(signal);try{return await op.read();}catch(error){active(signal);throw error;}},
  async write(before,enabled,signal){let op:Awaited<ReturnType<typeof operation>>|undefined;
   try{if(!owner)throw new MemoryCapabilityWriteError('rejected');op=await operation(signal);if(await op.read()!==before)throw new MemoryCapabilityWriteError('conflict');if(enabled===before)return before;
    if(await op.update({capabilities:{memoryEnabled:enabled}})!==enabled)throw new MemoryCapabilityWriteError('uncertain');const saved=await op.read();if(saved!==enabled)throw new MemoryCapabilityWriteError('uncertain');return saved;
   }catch(error){if(!live)throw retirementError;if(retiredSessions.has(options.session)||retiredSessions.has(options.client))throw new MemoryCapabilitySessionError();if(error instanceof MemoryCapabilitySessionError||error instanceof MemoryCapabilityWriteError)throw error;throw new MemoryCapabilityWriteError(op?.uncertain?'uncertain':'rejected');}
  },
 };
}
