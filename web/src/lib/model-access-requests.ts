import {computed,shallowRef} from 'vue';
import {ModelAccessWriteError} from './model-access-repository.ts';
import type {ModelAccessRepository} from './model-access-repository.ts';
import type {ModelAccessConfiguration} from './model-access.ts';
export type ModelAccessDomain='source'|'provider-save'|'provider-remove'|'availability'|'embedding';
export interface ModelAccessOperation{sequence:number;context:string;tenantId:string;domain:ModelAccessDomain;label:string;phase:'pending'|'acknowledged'|'unconfirmed'|'confirmed'|'rejected'|'reviewed';intent:Record<string,unknown>;status:string|null;reviewReady:boolean}
const labels:Record<ModelAccessDomain,string>={source:'Source change','provider-save':'Provider save','provider-remove':'Provider removal',availability:'Availability change',embedding:'Embedding change'};
const sameIds=(a:unknown,b:unknown)=>Array.isArray(a)&&Array.isArray(b)&&JSON.stringify([...a].sort())===JSON.stringify([...b].sort());
export function createModelAccessRequests(options:{repository:()=>ModelAccessRepository;contextKey:()=>string;tenantId:()=>string;canManage:()=>boolean;capability:(domain:ModelAccessDomain)=>boolean;accept:(domain:ModelAccessDomain,snapshot:ModelAccessConfiguration)=>void}){
 const records=shallowRef(new Map<string,ModelAccessOperation>()),checking=shallowRef(false);let sequence=0,revision=0,alive=true;
 const active=computed(()=>{const record=records.value.get(options.tenantId());return record&&['pending','acknowledged','unconfirmed'].includes(record.phase)?record:null;});
 const blocked=computed(()=>Boolean(active.value)),pending=computed(()=>Boolean(active.value&&['pending','acknowledged'].includes(active.value.phase)));
 function update(record:ModelAccessOperation,values:Partial<ModelAccessOperation>){if(!alive)return;const current=records.value.get(record.tenantId);if(current?.sequence!==record.sequence)return;records.value=new Map(records.value).set(record.tenantId,{...current,...values});}
 function unconfirmed(record=active.value){if(record&&['pending','acknowledged'].includes(record.phase))update(record,{phase:'unconfirmed',status:null});}
 function blocks(domain:ModelAccessDomain){const value=active.value;return Boolean(value&&(value.domain!==domain||value.phase==='unconfirmed'||value.context!==options.contextKey()));}
 function safeIntent(domain:ModelAccessDomain,body:unknown){const value=body as Record<string,unknown>;if(domain==='provider-save')return{provider:value.provider,allowed_models:[...(value.allowed_models as string[]??[])],replacement:Boolean(value.api_key||value.aws_access_key_id||value.aws_secret_access_key||value.aws_session_token)};if(domain==='provider-remove')return{uuid:body};if(domain==='source')return{mode:body};return structuredClone(value);}
 async function command<T>(domain:ModelAccessDomain,body:unknown,signal:AbortSignal,run:()=>Promise<T>):Promise<T>{
  if(!alive||!options.canManage()||!options.capability(domain)||blocked.value)throw new ModelAccessWriteError('rejected');
  const record:ModelAccessOperation={sequence:++sequence,tenantId:options.tenantId(),context:options.contextKey(),domain,label:labels[domain],phase:'pending',intent:safeIntent(domain,body),status:null,reviewReady:false};records.value=new Map(records.value).set(record.tenantId,record);revision++;
  const aborted=()=>{const current=records.value.get(record.tenantId);if(current?.sequence===record.sequence)unconfirmed(current);};signal.addEventListener('abort',aborted,{once:true});
  try{const returned=await run();const current=records.value.get(record.tenantId);if(current?.sequence===record.sequence){if(signal.aborted||record.context!==options.contextKey()||!options.canManage())unconfirmed(current);else update(record,{phase:'acknowledged'});}return returned;}
  catch(cause){update(record,{phase:cause instanceof ModelAccessWriteError&&cause.outcome==='rejected'?'rejected':'unconfirmed'});throw cause;}
  finally{signal.removeEventListener('abort',aborted);}
 }
 const repository:ModelAccessRepository={get mode(){return options.repository().mode;},host:signal=>options.repository().host(signal),readModelOptions:(signal,readOptions)=>options.repository().readModelOptions(signal,readOptions),async readConfigurations(signal){try{return await options.repository().readConfigurations(signal);}catch(cause){unconfirmed();throw cause;}},setSource:(mode,signal)=>command('source',mode,signal,()=>options.repository().setSource!(mode,signal)),saveProvider:(body,signal)=>command('provider-save',body,signal,()=>options.repository().saveProvider!(body,signal)),removeProvider:(uuid,signal)=>command('provider-remove',uuid,signal,()=>options.repository().removeProvider!(uuid,signal)),setAvailability:(body,signal)=>command('availability',body,signal,()=>options.repository().setAvailability!(body,signal)),setEmbedding:(body,signal)=>command('embedding',body,signal,()=>options.repository().setEmbedding!(body,signal)),testCredentials:(body,signal)=>{if(!options.canManage())throw new ModelAccessWriteError('rejected');return options.repository().testCredentials!(body,signal);},discoverModels:(body,signal)=>{if(!options.canManage())throw new ModelAccessWriteError('rejected');return options.repository().discoverModels!(body,signal);}};
 function confirm(domain:ModelAccessDomain){const current=active.value;if(current?.domain===domain&&current.context===options.contextKey())update(current,{phase:'confirmed',status:null});}
 function resolve(domain:ModelAccessDomain){const current=active.value;if(current?.domain===domain&&current.context===options.contextKey())update(current,{phase:'reviewed'});}
 function retire(){unconfirmed();}
 async function reconcile(){const current=active.value;if(!current||checking.value||current.phase!=='unconfirmed')return;checking.value=true;const context=options.contextKey();try{const snapshot=await options.repository().readConfigurations(new AbortController().signal);if(!alive||context!==options.contextKey()||active.value?.sequence!==current.sequence)return;const intent=current.intent;
   if(current.domain==='provider-save'){options.accept(current.domain,snapshot);update(current,{phase:'unconfirmed',reviewReady:true,status:'Saved provider state loaded. The credential replacement remains unconfirmed.'});return;}
   const matches=current.domain==='source'?snapshot.mode===intent.mode:current.domain==='provider-remove'?!snapshot.configurations.some(c=>c.uuid===intent.uuid):current.domain==='embedding'?sameIds(snapshot.enabled_embedding_models,intent.enabled_embedding_models):sameIds(snapshot.enabled_models,intent.enabled_models)&&sameIds(snapshot.disabled_providers,intent.disabled_providers);
   options.accept(current.domain,snapshot);update(current,{phase:'unconfirmed',reviewReady:true,status:matches?'Saved state loaded. Review it before making another change.':'Saved state differs from the previous request. Review it before making another change.'});
  }catch{update(current,{status:'Couldn’t check the saved operation. Try checking again.'});}finally{checking.value=false;}}
 function review(){const current=active.value;if(current?.reviewReady&&!checking.value)update(current,{phase:'reviewed'});}
 function dispose(){alive=false;records.value=new Map();}
 return{repository,active,blocked,pending,checking,blocks,confirm,resolve,unconfirmed,retire,reconcile,review,dispose,get revision(){return revision;}};
}

const eligibilityRevisions=new Map<string,number>();
export function publishModelAccessEligibility(tenantId:string,domains:(ModelAccessDomain|'catalog')[]){const revision=(eligibilityRevisions.get(tenantId)??0)+1;eligibilityRevisions.set(tenantId,revision);const detail={tenantId,revision,domains:[...domains]};if(typeof window!=='undefined')window.dispatchEvent(new CustomEvent('model-access-eligibility-change',{detail}));return detail;}
