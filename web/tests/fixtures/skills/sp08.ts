import type{Page}from'@playwright/test';
import{installSkillAvailability}from'./sp07';
export async function installSkillDelete(page:Page){
 const api=Object.assign(await installSkillAvailability(page),{deleteWrites:[]as{url:URL;body:Record<string,unknown>}[],rejectDelete:0,deleteReadErrors:0,deleted:false,loseDeleteResponse:false,deletionPresence:'absent' as 'absent'|'present'|'unavailable',removedDetail:null as unknown,beforeDelete:async()=>{}});
 await page.route('**/demo/catalogs/skills.json*',async route=>{
  const url=new URL(route.request().url()),view=url.searchParams.get('view'),id=url.searchParams.get('id')??'';
  if(api.deleted&&view==='detail'&&id==='skill-A'){await route.fulfill(api.deletionPresence==='present'?{json:{detail:api.removedDetail}}:{status:api.deletionPresence==='unavailable'?503:404,body:'Explicit ID read outcome'});return;}
  if(api.deleted&&!view&&api.deleteReadErrors>0){api.deleteReadErrors--;await route.fulfill({status:503,body:'Delete confirmation unavailable'});return;}
  if(view!=='delete'){await route.fallback();return;}
  const body=route.request().postDataJSON();api.deleteWrites.push({url,body:structuredClone(body)});await api.beforeDelete();
  if(api.rejectDelete>0){api.rejectDelete--;await route.fulfill({status:422,body:'Delete rejected'});return;}
  const target=String(body.id);api.removedDetail=structuredClone(api.details.get(target));api.details.delete(target);for(const key of api.files.keys())if(key.startsWith(target+':'))api.files.delete(key);const index=api.records.findIndex(row=>row.id===target);if(index>=0)api.records.splice(index,1);api.deleted=true;
  if(api.loseDeleteResponse){await route.abort('connectionreset');return;}await route.fulfill({json:{accepted:true}});
 });return api;
}
