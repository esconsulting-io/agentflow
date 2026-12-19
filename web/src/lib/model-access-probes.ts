import {computed,ref,shallowRef,watch} from 'vue';
import type { LLMKeyTestOptions } from "./responses/resources/models.ts";
import type {ModelAccessCatalog,ModelAccessModel} from './model-access.ts';
import type {ModelAccessRepository} from './model-access-repository.ts';
import type {ModelProviderDraft} from './model-access-provider-draft.ts';

export function modelProbeCredentials(draft:ModelProviderDraft|null):LLMKeyTestOptions|null {
 if(!draft)return null;
 if(draft.provider!=='bedrock')return draft.apiKey.trim()?{provider:draft.provider,api_key:draft.apiKey.trim()}:null;
 const clean=(value:string)=>Boolean(value)&&value.trim()===value;
 if(!clean(draft.region))return null;
 const base={provider:draft.provider,auth_mode:draft.authMode,aws_region:draft.region};
 if(draft.authMode==='api_key')return clean(draft.apiKey)?{...base,api_key:draft.apiKey}:null;
 if(!clean(draft.accessKeyId)||!clean(draft.secretAccessKey)||draft.sessionToken&&!clean(draft.sessionToken))return null;
 return{...base,aws_access_key_id:draft.accessKeyId,aws_secret_access_key:draft.secretAccessKey,...(draft.sessionToken?{aws_session_token:draft.sessionToken}:{})};
}
export interface ModelProbeView {testUnavailable?:boolean;discoveryUnavailable?:boolean;busy:boolean;kind:'test'|'refresh'|null;canTest:boolean;canRefresh:boolean;sampleLimited:boolean;error:string|null;status:string|null;tested:string[]}
export function createModelAccessProbes(options:{draft:()=>ModelProviderDraft|null;models:()=>ModelAccessModel[];repository:()=>ModelAccessRepository;contextKey:()=>string;catalogRevision:()=>number;canManage:()=>boolean;canTest:()=>boolean;canDiscover:()=>boolean;acceptCatalog:(value:ModelAccessCatalog)=>void}){
 const busy=ref(false),kind=ref<'test'|'refresh'|null>(null),error=ref<string|null>(null),status=ref<string|null>(null),tested=shallowRef<string[]>([]);
 let request:AbortController|null=null,alive=true;
 const credentials=computed(()=>modelProbeCredentials(options.draft()));
 const sample=computed(()=>{const all=options.models().map(m=>m.id),selected=options.draft()?.allowed.filter(id=>all.includes(id))??[];return[...new Set(selected.length?selected:all)];});
 const savedRefresh=computed(()=>{const d=options.draft();return Boolean(d?.provider==='bedrock'&&d.saved?.has_custom_key&&d.region&&d.region===d.saved.aws_region&&d.authMode===(d.saved.auth_mode??'api_key')&&!d.apiKey&&!d.accessKeyId&&!d.secretAccessKey&&!d.sessionToken);});
 const canTest=computed(()=>alive&&options.canManage()&&options.canTest()&&!busy.value&&Boolean(credentials.value)&&sample.value.length>0&&Boolean(options.repository().testCredentials));
 const canRefresh=computed(()=>alive&&options.canManage()&&options.canDiscover()&&!busy.value&&options.draft()?.provider==='bedrock'&&Boolean(credentials.value&&options.repository().discoverModels||savedRefresh.value));
 const view=computed<ModelProbeView>(()=>({busy:busy.value,kind:kind.value,canTest:canTest.value,canRefresh:canRefresh.value,sampleLimited:sample.value.length>3,error:error.value,status:status.value,tested:tested.value}));
 function clear(){request?.abort();request=null;busy.value=false;kind.value=null;error.value=null;status.value=null;tested.value=[];}
 const identity=()=>{const d=options.draft();return JSON.stringify([options.contextKey(),d?.provider,d?.saved?.uuid,d?.revision,options.catalogRevision(),options.canManage(),options.canTest(),options.canDiscover()]);};
 const stop=watch(identity,clear,{flush:'sync'});
 function begin(operation:'test'|'refresh'){clear();const current=request=new AbortController(),captured=identity();busy.value=true;kind.value=operation;return{current,accepts:()=>alive&&request===current&&!current.signal.aborted&&captured===identity()};}
 function finish(current:AbortController){if(request!==current)return;request=null;busy.value=false;kind.value=null;}
 async function test(){if(!canTest.value||!credentials.value)return;const body={...credentials.value,models:sample.value.slice(0,3)},repository=options.repository(),{current,accepts}=begin('test');
  try{const result=await repository.testCredentials!(body,current.signal);if(!accepts())return;if(result.valid!==true){error.value='Key test failed. Check the replacement credentials and selected models, then try again.';return;}tested.value=[...new Set(result.tested_models)].filter(id=>body.models.includes(id));status.value='API key test succeeded.';}
  catch{if(accepts())error.value='Key test failed. Check the replacement credentials and selected models, then try again.';}
  finally{finish(current);}
 }
 async function refresh(){if(!canRefresh.value)return;const body=credentials.value,repository=options.repository(),{current,accepts}=begin('refresh');
  try{const catalog=body?await repository.discoverModels!(body,current.signal):await repository.readModelOptions(current.signal,{refresh:true});if(!accepts())return;finish(current);options.acceptCatalog(catalog);status.value='Bedrock models discovered.';}
  catch{if(accepts())error.value='Couldn’t discover Bedrock models. Your previous choices are still available. Try again.';}
  finally{finish(current);}
 }
 function dispose(){alive=false;clear();stop();}
 return{busy,view,test,refresh,clear,dispose};
}
