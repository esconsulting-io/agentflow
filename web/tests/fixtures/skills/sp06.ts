import type { Page } from '@playwright/test';
import { installSkillBundle } from './sp05';
export type SkillsFixtureWrite = { operation:'create'|'update'; id:string; body:Record<string,unknown>; url:URL };
export async function installSkillSave(page:Page) {
  const base=await installSkillBundle(page);
  const api=Object.assign(base,{
    operations:[] as SkillsFixtureWrite[],lookupReads:[] as URL[],storedWrites:0,
    rejectWrites:0,readbackFailures:0,dropCreateResponse:false,provisionalDescription:'',
    beforeWrite:async(_write:SkillsFixtureWrite)=>{},
    afterStore:async(_write:SkillsFixtureWrite)=>{},
  });
  await page.route('**/demo/catalogs/skills.json*',async route=>{
    const url=new URL(route.request().url()),view=url.searchParams.get('view');
    if(view==='lookup'){
      api.lookupReads.push(url);
      if(api.readbackFailures>0){api.readbackFailures--;await route.fulfill({status:503,body:'Explicit confirmation read failure'});return;}
      const detail=[...api.details.values()].find(detail=>detail.name===url.searchParams.get('name'));
      await route.fulfill(detail?{json:{detail:structuredClone(detail)}}:{status:404,body:'Skill not found'});return;
    }
    if(view==='detail'&&api.storedWrites&&api.readbackFailures>0){api.readbackFailures--;await route.fulfill({status:503,body:'Explicit confirmation read failure'});return;}
    if(view!=='create'&&view!=='update'){await route.fallback();return;}
    const id=view==='create'?'skill-C':url.searchParams.get('id')??'',body=route.request().postDataJSON() as Record<string,unknown>;
    const call:SkillsFixtureWrite={operation:view,id,body:structuredClone(body),url};api.operations.push(call);await api.beforeWrite(call);
    if(api.rejectWrites>0){api.rejectWrites--;await route.fulfill({status:422,json:{message:'The save was rejected.'}});return;}
    const previous=api.details.get(id);
    if(view==='update'&&(!previous||body.expected_revision!==previous.revision)){await route.fulfill({status:409,json:{message:'The skill changed. Reload current values.'}});return;}
    if(view==='update'&&Object.hasOwn(body,'name')){await route.fulfill({status:400,json:{message:'Existing names are immutable.'}});return;}
    const files=body.files as Record<string,string>;
    for(const path of (body.delete_files??[]) as string[])api.files.delete(`${id}:${path}`);
    for(const[path,content]of Object.entries(files))api.files.set(`${id}:${path}`,content);
    const detail={
      ...(previous??{id,name:String(body.name),source:'User',available:true,tags:[],agents:[],scopeLabel:'Department override'}),
      description:String(body.description),body:String(body.body),tags:structuredClone(body.tags as string[]),
      required_tools:structuredClone(body.required_tools as string[]),editable:true,
      files:[...api.files.entries()].filter(([key])=>key.startsWith(id+':')).map(([key,content])=>({path:key.slice(id.length+1),size:content.length})),
      revision:(previous?.revision??0)+1,
    };
    api.details.set(id,detail);
    const record={id,name:detail.name,description:detail.description,source:detail.source,tags:[...detail.tags],agents:[],available:detail.available,scopeLabel:'Department override'};
    const index=api.records.findIndex(record=>record.id===id);if(index<0)api.records.push(record);else api.records.splice(index,1,record);
    api.storedWrites++;
    await api.afterStore(call);
    if(view==='create'&&api.dropCreateResponse){await route.abort('connectionreset');return;}
    await route.fulfill({json:{detail:{...structuredClone(detail),...(api.provisionalDescription?{description:api.provisionalDescription}:{})}}});
  });
  return api;
}
