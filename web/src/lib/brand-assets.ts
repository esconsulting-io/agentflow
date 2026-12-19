export const brandAssetFields=['website_url','favicon_url','logo_url','icon_url'] as const;
export type BrandAssetField=typeof brandAssetFields[number];
export type BrandAssets=Record<BrandAssetField,string|null>;
export class BrandSessionError extends Error{}
export class BrandWriteError extends Error{readonly kind:'rejected'|'uncertain'|'conflict'|'forbidden';readonly current?:BrandAssets;constructor(kind:BrandWriteError['kind'],current?:BrandAssets){super(kind);this.kind=kind;this.current=current;}}
export interface BrandAssetsRepository{key:string;read(signal:AbortSignal):Promise<BrandAssets>;write(before:BrandAssets,after:BrandAssets,signal:AbortSignal):Promise<BrandAssets>;retire():void}
export function brandAssetsPatch(before:BrandAssets,after:BrandAssets){return Object.fromEntries(brandAssetFields.filter(key=>before[key]!==after[key]).map(key=>[key,after[key]])) as Partial<BrandAssets>;}
const blank=()=>Object.fromEntries(brandAssetFields.map(key=>[key,''])) as Record<BrandAssetField,string>;
function values(draft:Record<BrandAssetField,string>):BrandAssets{return Object.fromEntries(brandAssetFields.map(key=>[key,draft[key].trim()||null])) as BrandAssets;}
export function brandAssetUrl(value:string){if(!value.trim())return true;try{const url=new URL(value.trim());return ['https:','http:'].includes(url.protocol)&&Boolean(url.hostname)&&!url.username&&!url.password&&value.trim().length<=2048;}catch{return false;}}
export function createBrandAssets(repository:BrandAssetsRepository,changed:()=>void){
 const state={phase:'loading' as 'loading'|'ready'|'saving'|'error'|'conflict'|'uncertain'|'forbidden'|'retired',baseline:null as BrandAssets|null,draft:blank(),message:'',reading:false};
 let alive=true,operation:AbortController|null=null,attempt:{before:BrandAssets;after:BrandAssets}|null=null;
 const active=(request:AbortController)=>alive&&operation===request&&!request.signal.aborted;
 const dirty=()=>Boolean(state.baseline&&brandAssetFields.some(key=>state.draft[key]!== (state.baseline![key]??'')));
 const busy=()=>state.phase==='saving'||state.reading||state.phase==='loading';
 function reset(value:BrandAssets){state.baseline={...value};state.draft=Object.fromEntries(brandAssetFields.map(key=>[key,value[key]??''])) as typeof state.draft;state.phase='ready';attempt=null;}
 function retire(){if(!alive)return;alive=false;operation?.abort();state.baseline=null;state.draft=blank();attempt=null;state.reading=false;state.phase='retired';state.message='The original Brand session ended. Reopen the workspace.';changed();}
 function failure(error:unknown){if(error instanceof BrandSessionError){retire();return true;}return false;}
 async function load(){if(!alive||busy()&&state.baseline||attempt)return;operation?.abort();const request=operation=new AbortController();state.phase='loading';state.message='';changed();try{const saved=await repository.read(request.signal);if(active(request))reset(saved);}catch(error){if(!active(request)||failure(error))return;state.phase='error';state.message='Couldn’t load brand assets. Try again.';}finally{if(active(request))changed();}}
 function edit(key:BrandAssetField,value:string){if(!alive||!state.baseline||busy()||['uncertain','forbidden','retired'].includes(state.phase))return;state.draft[key]=value;if(state.phase==='error')state.phase='ready';if(state.phase==='ready')state.message='';changed();}
 async function save(){
  if(!alive||busy()||!state.baseline||!dirty()||['uncertain','forbidden','retired'].includes(state.phase))return;
  if(brandAssetFields.some(key=>!brandAssetUrl(state.draft[key]))){state.message='Enter an absolute http:// or https:// URL, or leave the field empty.';changed();return;}
  const before={...state.baseline},after=values(state.draft);operation?.abort();const request=operation=new AbortController();state.phase='saving';state.message='';changed();
  try{const saved=await repository.write(before,after,request.signal);if(!active(request))return;reset(saved);state.message=before.website_url!==after.website_url?'Brand assets saved. The brand profile may update separately after a website change.':'Brand assets saved.';}
  catch(error){if(!active(request)||failure(error))return;if(error instanceof BrandWriteError&&error.kind==='conflict'&&error.current){for(const key of brandAssetFields)if(after[key]===before[key])state.draft[key]=error.current[key]??'';state.baseline={...error.current};state.phase='conflict';state.message='These assets changed before saving. Review the current values and your retained edits.';}else if(error instanceof BrandWriteError&&error.kind==='forbidden'){state.phase='forbidden';state.message='Brand changes require branding write or tenant administrator permission. Your edits are retained.';}else if(error instanceof BrandWriteError&&error.kind==='rejected'){state.phase='error';state.message='The asset change was rejected. Your edits are retained for an explicit retry.';}else{attempt={before,after};state.phase='uncertain';state.message='The change may have reached the service. Check saved state before another change.';}}
  finally{if(active(request))changed();}
 }
 async function check(){if(!alive||busy()||state.phase!=='uncertain'||!attempt)return;const expected=attempt;operation?.abort();const request=operation=new AbortController();state.reading=true;changed();try{const saved=await repository.read(request.signal);if(!active(request))return;const patch=brandAssetsPatch(expected.before,expected.after);if(Object.keys(patch).every(key=>saved[key as BrandAssetField]===expected.after[key as BrandAssetField])){reset(saved);state.message='Brand assets confirmed saved.';}else{state.baseline={...saved};state.message='Current saved values do not confirm this change. Review them before leaving; the change will not be repeated.';}}catch(error){if(!active(request)||failure(error))return;state.message='Couldn’t check saved state. The change remains unconfirmed.';}finally{if(active(request)){state.reading=false;changed();}}}
 function discardLocal(){if(!alive||busy())return false;if(state.baseline)reset(state.baseline);state.message='';changed();return true;}
 return{state,load,edit,save,check,discardLocal,retire,get dirty(){return dirty();},get busy(){return busy();},get contextBlocked(){return busy()||state.phase==='uncertain';},get valid(){return brandAssetFields.every(key=>brandAssetUrl(state.draft[key]));}};
}
