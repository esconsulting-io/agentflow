import type {WorkspaceSession} from './core-session.ts';
import { hasSessionAuthorization } from "./local-session.ts";
import { coreSession } from "./core-session.ts";
import { getSettingsApiV1SettingsGet, getTenantBrandAssetsApiV1TenantBrandAssetsGet, putTenantBrandAssetsApiV1TenantBrandAssetsPut } from '@es-agentflow/sdk';
import {brandAssetFields,brandAssetsPatch,BrandSessionError,BrandWriteError,type BrandAssets,type BrandAssetsRepository} from './brand-assets.ts';
const retired=new WeakSet<WorkspaceSession>();
export function retireSdkBrandSession(session:WorkspaceSession){retired.add(session);}
export function isSdkBrandSessionRetired(session:WorkspaceSession){return retired.has(session);}
const record=(value:unknown):value is Record<string,unknown>=>Boolean(value)&&typeof value==='object'&&!Array.isArray(value);
function assets(value:unknown):BrandAssets{if(!record(value)||brandAssetFields.some(key=>!(key in value)||value[key]!==null&&typeof value[key]!=='string'))throw Error('Incomplete brand assets.');return Object.fromEntries(brandAssetFields.map(key=>[key,value[key]])) as BrandAssets;}
export function createSdkBrandAssetsRepository(options:{client:WorkspaceSession;session:WorkspaceSession;fetch?:typeof fetch}):BrandAssetsRepository{
 const tenant=new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant'),lifetime=new AbortController();let live=true,owner:string|null=null;
 function retire(){live=false;lifetime.abort();}
 function active(signal:AbortSignal){if(!live||retired.has(options.session)||retired.has(options.client))throw new BrandSessionError();signal.throwIfAborted();}
 async function operation(signal:AbortSignal){
  active(signal);const headers=new Headers(await options.client.auth.headers());active(signal);
  if(!hasSessionAuthorization(options.client, headers))throw new BrandSessionError();
  const extra_headers=Object.fromEntries(Object.entries(options.client.transport.extra_headers).filter(([key])=>!key.toLowerCase().startsWith('x-agentflow-scope-')));
  if(new Headers(extra_headers).get('x-agentflow-tenant')!==tenant){retire();throw new BrandSessionError();}
  let dispatched=false,rejection:'rejected'|'forbidden'|null=null;
  const requestHeaders = new Headers(extra_headers);
  headers.forEach((value, key) => requestHeaders.set(key, value));
  const request = coreSession(options.client.endpoint, requestHeaders, options.client.transport.timeout,
    AbortSignal.any([signal, lifetime.signal]), async request => {
      active(signal);
      if (request.method === 'PUT') dispatched = true;
      const response = await (options.fetch ?? fetch)(request, { cache: 'no-store' });
      if (response.status === 401) { retire(); throw new BrandSessionError(); }
      if (request.method === 'PUT' && [400,403,413,415,422].includes(response.status)) {
        rejection = response.status === 403 ? 'forbidden' : 'rejected';
      }
      active(signal);
      return response;
    });
  const {data: raw} = await getSettingsApiV1SettingsGet(request());
  active(signal);
  if(!record(raw)||typeof raw.user_id!=='string'||!raw.user_id||typeof raw.tenant_name!=='string'||!raw.tenant_name)throw Error('Brand ownership could not be verified.');
  const identity=JSON.stringify([raw.tenant_name,raw.user_id]);if(tenant!==null&&raw.tenant_name!==tenant||owner!==null&&identity!==owner){retire();throw new BrandSessionError();}owner=identity;
  return {
    async read() {
      const { data } = await getTenantBrandAssetsApiV1TenantBrandAssetsGet(request());
      active(signal);
      return assets(data);
    },
    async update(body: Partial<BrandAssets>) {
      await putTenantBrandAssetsApiV1TenantBrandAssetsPut({ ...request(), body });
      active(signal);
    },
    get outcome(){return rejection??(dispatched?'uncertain':'rejected');},
  };
 }
 type Operation=Awaited<ReturnType<typeof operation>>;
 return{key:crypto.randomUUID(),retire,
  async read(signal){try{return await(await operation(signal)).read();}catch(error){active(signal);throw error;}},
  async write(before,after,signal){let op:Operation|null=null;try{
   if(!owner)throw new BrandWriteError('rejected');op=await operation(signal);const saved=await op.read(),patch=brandAssetsPatch(before,after);
   if(Object.keys(patch).some(key=>saved[key as keyof BrandAssets]!==before[key as keyof BrandAssets]))throw new BrandWriteError('conflict',saved);
   if(!Object.keys(patch).length)return saved;
   await op.update(patch);active(signal);const confirmed=await op.read();
   if(Object.keys(patch).some(key=>confirmed[key as keyof BrandAssets]!==after[key as keyof BrandAssets]))throw new BrandWriteError('uncertain');return confirmed;
  }catch(error){active(signal);if(error instanceof BrandWriteError)throw error;throw new BrandWriteError(op?.outcome??'rejected');}},
 };
}
