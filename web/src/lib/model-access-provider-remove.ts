import {computed,ref,shallowRef,watch} from 'vue';
import {flattenModelCatalog,tenantEmbeddingCovered} from './model-access.ts';
import type {ModelAccessCatalog,ModelAccessConfiguration,ModelEmbeddingPolicy} from './model-access.ts';
import type {ModelProviderDraft} from './model-access-provider-draft.ts';
import {ModelAccessWriteError} from './model-access-repository.ts';
import type {ModelAccessRepository} from './model-access-repository.ts';
export interface ModelRemoveTarget{uuid:string;provider:string;name:string}
export interface ModelRemoveView{unsupported?:boolean;available:boolean;busy:boolean;uncertain:boolean;confirmation:ModelRemoveTarget|null;error:string|null;status:string|null}
export function providerRemoveCoverage(config:ModelAccessConfiguration,catalog:ModelAccessCatalog,uuid:string,embeddingPolicy:ModelEmbeddingPolicy='provider-allowlist'):string|null{
 if(config.mode!=='byo')return null;
 const external=new Set(config.provider_options.filter(p=>p.provider_type==='external').map(p=>p.provider));
 const remaining=config.configurations.filter(c=>c.uuid!==uuid&&c.has_custom_key&&c.provider_type!=='external'&&!external.has(c.provider));
 if(!remaining.length)return'Switch to platform mode before removing the last BYO provider key.';
 const models=flattenModelCatalog(catalog).filter(m=>remaining.some(c=>c.provider===m.provider&&c.allowed_models.includes(m.id)));
 if(!models.some(m=>m.category==='chat'))return'Keep at least one allowed chat model.';
 const embeddingReady=embeddingPolicy==='tenant-selection'?tenantEmbeddingCovered(config,catalog,new Set(remaining.map(key=>key.provider))):models.some(m=>m.provider==='openai'&&m.category==='embedding');
 if(!embeddingReady)return embeddingPolicy==='tenant-selection'?'Keep a provider key for the selected embedding model.':'Keep an allowed OpenAI embedding model for knowledge base search.';
 return null;
}
export function createModelProviderRemove(options:{embeddingPolicy?:()=>ModelEmbeddingPolicy;draft:()=>ModelProviderDraft|null;config:()=>ModelAccessConfiguration|null;catalog:()=>ModelAccessCatalog|null;repository:()=>ModelAccessRepository;contextKey:()=>string;canManage:()=>boolean;tenantMode:()=>boolean;available:()=>boolean;blocked:()=>boolean;beforeRemove:()=>void;reconciled?:()=>void;accept:(value:ModelAccessConfiguration,hydrate:boolean)=>void}){
 const busy=ref(false),uncertain=ref(false),confirmation=shallowRef<ModelRemoveTarget|null>(null),error=ref<string|null>(null),status=ref<string|null>(null);
 let request:AbortController|null=null,alive=true,target:ModelRemoveTarget|null=null,acknowledged=false;
 const available=computed(()=>alive&&options.canManage()&&options.tenantMode()&&options.available()&&!options.blocked()&&!busy.value&&!uncertain.value&&Boolean(options.draft()?.saved)&&Boolean(options.repository().removeProvider));
 const view=computed<ModelRemoveView>(()=>({available:available.value,busy:busy.value,uncertain:uncertain.value,confirmation:confirmation.value,error:error.value,status:status.value}));
 const identity=()=>{const d=options.draft();return JSON.stringify([options.contextKey(),d?.provider,d?.saved?.uuid,options.canManage(),options.available()]);};
 function clear(){request?.abort();request=null;busy.value=false;uncertain.value=false;confirmation.value=null;error.value=null;status.value=null;target=null;acknowledged=false;}
 const stop=watch(identity,clear,{flush:'sync'});
 function open(){if(!available.value)return;const d=options.draft()!;confirmation.value={provider:d.provider,name:d.name,uuid:d.saved!.uuid};error.value=null;status.value=null;}
 function cancel(){if(!busy.value)confirmation.value=null;}
 function settle(snapshot:ModelAccessConfiguration,reportedRemoved:boolean){const selected=target;request=null;busy.value=false;confirmation.value=null;options.accept(snapshot,true);uncertain.value=false;error.value=null;const replacement=selected&&snapshot.configurations.some(c=>c.provider===selected.provider);status.value=replacement?'The previous provider configuration is no longer saved.':reportedRemoved?'Provider removed.':'No saved provider remains.';}
 async function confirm(){const chosen=confirmation.value;if(!chosen||!available.value)return;const d=options.draft(),config=options.config(),catalog=options.catalog();if(!d||d.provider!==chosen.provider||d.saved?.uuid!==chosen.uuid||!config||!catalog){confirmation.value=null;error.value='The saved provider changed. Reopen removal to review it.';return;}
  const coverage=providerRemoveCoverage(config,catalog,chosen.uuid,options.embeddingPolicy?.());if(coverage){confirmation.value=null;error.value=coverage;return;}
  options.beforeRemove();target={...chosen};acknowledged=false;const current=request=new AbortController(),captured=identity();busy.value=true;error.value=null;status.value=null;const accepts=()=>alive&&request===current&&!current.signal.aborted&&captured===identity();let responded=false;
  try{const removed=await options.repository().removeProvider!(chosen.uuid,current.signal);if(!accepts())return;responded=true;acknowledged=removed===true;const snapshot=await options.repository().readConfigurations(current.signal);if(!accepts())return;const present=snapshot.configurations.some(c=>c.uuid===chosen.uuid);if(!acknowledged&&!present){settle(snapshot,false);return;}if(!acknowledged||present){options.accept(snapshot,false);confirmation.value=null;uncertain.value=true;error.value='Provider removal was not confirmed. Check saved state before trying again.';return;}settle(snapshot,true);}
  catch(cause){if(!accepts())return;confirmation.value=null;uncertain.value=responded||!(cause instanceof ModelAccessWriteError&&cause.outcome==='rejected');error.value=uncertain.value?'Provider removal was not confirmed. Check saved state before trying again.':'Couldn’t remove provider. The saved configuration and your draft are still available to retry.';}
  finally{if(request===current){request=null;busy.value=false;}}
 }
 async function reconcile(){if(!alive||busy.value||!uncertain.value||!target)return;const selected={...target},current=request=new AbortController(),captured=identity();busy.value=true;const accepts=()=>alive&&request===current&&!current.signal.aborted&&captured===identity();try{const snapshot=await options.repository().readConfigurations(current.signal);if(!accepts())return;if(!snapshot.configurations.some(c=>c.uuid===selected.uuid)){settle(snapshot,acknowledged);return;}options.accept(snapshot,false);uncertain.value=false;error.value=null;status.value='Provider is still saved. Review it before trying removal again.';options.reconciled?.();}catch{if(accepts())error.value='Couldn’t check saved provider state. Try checking again.';}finally{if(request===current){request=null;busy.value=false;}}}
 function dispose(){alive=false;clear();stop();}
 return{busy,uncertain,view,open,cancel,confirm,reconcile,clear,dispose};
}
