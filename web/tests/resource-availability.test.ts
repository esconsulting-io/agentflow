import {test} from 'node:test';
import assert from 'node:assert/strict';
import {availabilitySource} from '../src/lib/resource-availability.ts';
import type {EffectiveConfig,ScopePath} from '../src/lib/responses/resources/admin_scopes.ts';

const hq={provider:'standalone',scope_type:'hq',scope_id:'1'};
const account={...hq,scope_type:'account'};
const path={scope:account,path:[hq,account],segments:[{ref:hq,display_name:'East'},{ref:account,display_name:'Athens'}]} as ScopePath;
test('skill overrides retain the original name-based binding for edits and resets',()=>{
  const binding={...account,resource_type:'skill',resource_id:'scheduling',binding_action:'remove',binding_document:{enabled:false}};
  const config={resource_bindings:[binding]} as unknown as EffectiveConfig;
  const source=availabilitySource(path,config,'skill',['skill-1','scheduling'],true);
  assert.equal(source.localResourceId,'scheduling');
});
for(const type of ['skill','artifact_type','sub_agent','tool','mcp_server','integration']){
 test(type+' uses scope identity, independent of labels, order and equal values',()=>{
  const bindings=[account,hq].map(ref=>({...ref,resource_type:type,resource_id:'a',binding_action:'remove',binding_document:{enabled:false}}));
  const config={resource_bindings:bindings} as unknown as EffectiveConfig;
  const source=availabilitySource(path,config,type,['a'],true);
  assert.equal(source.local,true);
  assert.equal(source.createdIn,'Tenant');
  assert.deepEqual(source.parent,{name:'East',enabled:false});
  assert.equal(availabilitySource(path,config,type,['a'],true,hq).createdIn,'East');
  const owned=availabilitySource(path,config,type,['a'],true,account);
  assert.equal(owned.createdIn,'This account');
  assert.equal(owned.parent,undefined);
  assert.equal(owned.local,false);
  assert.equal(availabilitySource(path,config,type,['other'],true).local,false);
 });
}
