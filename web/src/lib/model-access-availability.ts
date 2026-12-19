import {computed,ref,shallowRef,watch} from 'vue';
import {modelUnavailabilityReason,providerOptions,platformChatModels,platformChatEligible} from './model-access.ts';
import type {ModelAccessCatalog,ModelAccessConfiguration,ModelAccessModel} from './model-access.ts';
import {ModelAccessWriteError} from './model-access-repository.ts';
import type {ModelAccessRepository} from './model-access-repository.ts';
export interface ModelAvailabilityIntent{disabled_providers:string[];enabled_models:string[]}
export interface ModelUnavailableSelection{id:string;name:string;reason:string}
export interface ModelAvailabilityView{available?:boolean;busy:boolean;dirty:boolean;uncertain:boolean;canEdit:boolean;error:string|null;status:string|null;disabledProviders:string[];selected:string[];unsupported:ModelUnavailableSelection[];hasBlockingSelections:boolean;savedCount:number;pendingCount:number}
export {platformChatModels,platformChatEligible} from './model-access.ts';
const sorted=(ids:readonly string[])=>[...new Set(ids)].sort();
const same=(a:ModelAvailabilityIntent,b:ModelAvailabilityIntent)=>JSON.stringify([sorted(a.disabled_providers),sorted(a.enabled_models)])===JSON.stringify([sorted(b.disabled_providers),sorted(b.enabled_models)]);
export function createModelAccessAvailability(options:{config:()=>ModelAccessConfiguration|null;catalog:()=>ModelAccessCatalog|null;repository:()=>ModelAccessRepository;contextKey:()=>string;canManage:()=>boolean;platformMode:()=>boolean;available:()=>boolean;blocked:()=>boolean;accept:(value:ModelAccessConfiguration)=>void}){
 const draft=shallowRef<ModelAvailabilityIntent|null>(null),busy=ref(false),uncertain=ref(false),error=ref<string|null>(null),status=ref<string|null>(null);
 let request:AbortController|null=null,draining:Promise<void>|null=null,alive=true;
 const models=computed(()=>platformChatModels(options.catalog()));
 const saved=computed<ModelAvailabilityIntent>(()=>({disabled_providers:[...(options.config()?.disabled_providers??[])],enabled_models:[...(options.config()?.enabled_models??[])]}));
 const intent=computed(()=>draft.value??saved.value),dirty=computed(()=>draft.value!==null&&!same(draft.value,saved.value));
 const unsupported=computed<ModelUnavailableSelection[]>(()=>intent.value.enabled_models.filter(id=>!models.value.some(m=>m.id===id&&platformChatEligible(m))).map(id=>{const model=models.value.find(m=>m.id===id);return{id,name:model?.name??id,reason:model?modelUnavailabilityReason(model):'This saved selection is not an available AgentFlow chat model.'};}));
 const newlyUnsupported=computed(()=>unsupported.value.filter(item=>!saved.value.enabled_models.includes(item.id)));
 const canEdit=computed(()=>alive&&options.canManage()&&options.platformMode()&&options.available()&&!options.blocked()&&!uncertain.value&&Boolean(options.repository().setAvailability));
 const view=computed<ModelAvailabilityView>(()=>({busy:busy.value,dirty:dirty.value,uncertain:uncertain.value,canEdit:canEdit.value,available:options.available(),error:error.value,status:status.value,disabledProviders:intent.value.disabled_providers,selected:intent.value.enabled_models,unsupported:unsupported.value,hasBlockingSelections:newlyUnsupported.value.length>0,savedCount:saved.value.enabled_models.length,pendingCount:intent.value.enabled_models.length}));
 const identity=()=>JSON.stringify([options.contextKey(),options.canManage(),options.available()]);
 function clear(){request?.abort();request=null;draining=null;draft.value=null;busy.value=false;uncertain.value=false;error.value=null;status.value=null;}
 const stop=watch(identity,clear,{flush:'sync'});
 async function drain(){if(draining||!alive||uncertain.value||!draft.value)return draining;const captured=identity();
  const run=async()=>{busy.value=true;try{while(alive&&captured===identity()&&draft.value&&!uncertain.value){
   if(newlyUnsupported.value.length){error.value='Review unavailable selections before saving availability.';return;}
   const payload:ModelAvailabilityIntent={disabled_providers:sorted(draft.value.disabled_providers),enabled_models:sorted(draft.value.enabled_models)},current=request=new AbortController();let acknowledged=false;
   const accepts=()=>alive&&request===current&&!current.signal.aborted&&captured===identity();
   try{await options.repository().setAvailability!(payload,current.signal);acknowledged=true;const snapshot=await options.repository().readConfigurations(current.signal);if(!accepts())return;
    const actual={disabled_providers:snapshot.disabled_providers,enabled_models:snapshot.enabled_models};if(!same(payload,actual))throw new ModelAccessWriteError('unconfirmed');options.accept(snapshot);
    if(draft.value&&same(draft.value,actual)){draft.value=null;error.value=null;status.value='Availability saved.';return;}
   }catch(cause){if(!accepts())return;uncertain.value=acknowledged||!(cause instanceof ModelAccessWriteError&&cause.outcome==='rejected');error.value=uncertain.value?'Couldn’t confirm availability. Check saved state before trying again.':'Couldn’t save availability. Your latest changes are still available to retry.';status.value=null;return;}
   finally{if(request===current)request=null;}
  }}finally{if(captured===identity())busy.value=false;}};
  const promise=run();draining=promise;try{await promise;}finally{if(draining===promise)draining=null;}
 }
 function change(next:ModelAvailabilityIntent){if(!canEdit.value)return;draft.value={disabled_providers:[...next.disabled_providers],enabled_models:[...next.enabled_models]};error.value=null;status.value=null;void drain();}
 function provider(id:string,enabled:boolean){const config=options.config();if(!canEdit.value||!config||!providerOptions(config).some(p=>p.provider===id))return;const current=intent.value;change({...current,disabled_providers:enabled?current.disabled_providers.filter(p=>p!==id):[...new Set([...current.disabled_providers,id])]});}
 function model(id:string,enabled:boolean){const option=models.value.find(m=>m.id===id);if(!canEdit.value||!option||!platformChatEligible(option)||intent.value.disabled_providers.includes(option.provider))return;const current=intent.value;change({...current,enabled_models:enabled?[...new Set([...current.enabled_models,id])]:current.enabled_models.filter(value=>value!==id)});}
 function removeUnsupported(id:string){if(!canEdit.value||!unsupported.value.some(item=>item.id===id))return;change({...intent.value,enabled_models:intent.value.enabled_models.filter(value=>value!==id)});}
 async function retry(){if(!canEdit.value||busy.value||!dirty.value||newlyUnsupported.value.length)return;error.value=null;status.value=null;await drain();}
 async function reconcile(){if(!alive||busy.value||!uncertain.value)return;const current=request=new AbortController(),captured=identity();busy.value=true;try{const snapshot=await options.repository().readConfigurations(current.signal);if(!alive||request!==current||current.signal.aborted||captured!==identity())return;options.accept(snapshot);uncertain.value=false;if(draft.value&&same(draft.value,{disabled_providers:snapshot.disabled_providers,enabled_models:snapshot.enabled_models})){draft.value=null;error.value=null;status.value='Availability saved.';}else error.value='Saved state differs from your latest choices. Review and retry availability.';}catch{if(alive&&request===current)error.value='Couldn’t check saved availability. Try checking again.';}finally{if(request===current){request=null;busy.value=false;}}}
 function dispose(){alive=false;clear();stop();}
 return{models,view,busy,uncertain,dirty,provider,model,removeUnsupported,retry,reconcile,clear,dispose};
}
