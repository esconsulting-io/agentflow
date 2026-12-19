import test from 'node:test';
import assert from 'node:assert/strict';
import {safeReturnTo} from '../src/lib/auth-session.ts';
test('Artifacts and its Chat destination preserve exact authenticated context',()=>{
 const origin='https://app.example.invalid';
 for(const route of ['/configuration/artifacts','/chat/conversations']){
  const exact=route+'?tenant=tenant-a&provider=standalone&scopeType=tenant#review';
  assert.equal(safeReturnTo(exact,origin),exact);
  assert.equal(safeReturnTo(route+'/unsupported',origin),'/');
  assert.equal(safeReturnTo(route+'-lookalike',origin),'/');
 }
});
