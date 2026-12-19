import {costUserApi} from './cost-user-api.ts';
import type {CostFixtureBase} from './cost-api.ts';
export function costTemplateApi(base:CostFixtureBase='XT'){
 const api=costUserApi(base),previous=api.fetch.bind(api),templateWrites:Array<Record<string,unknown>>=[];
 const templateControl={loseResponse:false,dropBeforeWrite:false,failConfirmation:false,normalizedCap:null as string|null};
 async function fetch(url:URL,method='GET',body:unknown=null){
  if(method==='GET'||url.pathname.split('/').at(-1)!=='template')return previous(url,method,body);
  const view='template';api.calls.push({view,method,url:new URL(url),body:structuredClone(body)});
  const value=body as {expected_lock_version:number;document:typeof api.records.template.document},amount=Number(value.document.monthly_cap_usd);
  if(!Number.isFinite(amount)||amount<.01)return{status:422,json:{message:'Invalid account default.',outcome:'rejected'}};
  if(value.expected_lock_version!==api.records.template.lock_version)return{status:409,json:{message:'Account default changed. Reload the saved default before saving.'}};
  const failure=api.failures.get('setTemplate');await api.beforeWrite('template',body);
  if(failure)return{status:failure,json:{message:'Account default update rejected.',outcome:'rejected'}};
  if(templateControl.dropBeforeWrite){templateControl.dropBeforeWrite=false;return{status:200,json:{},loseResponse:true};}
  templateWrites.push(structuredClone(value));api.records.template.document=structuredClone(value.document);api.records.template.document.monthly_cap_usd=templateControl.normalizedCap??String(value.document.monthly_cap_usd);api.records.template.version++;api.records.template.lock_version++;
  if(templateControl.failConfirmation)api.failures.set('template',503);const lost=templateControl.loseResponse;templateControl.loseResponse=false;return{status:200,json:structuredClone(api.records.template),loseResponse:lost};
 }
 return Object.assign(api,{fetch,templateWrites,templateControl});
}
