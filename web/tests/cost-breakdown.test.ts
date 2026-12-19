import test from 'node:test';
import assert from 'node:assert/strict';
import {parseCostSummary,parseCostEnforcement} from '../src/lib/cost.ts';
import {costAgentRows,costModelRows,costUserRows,sortedCostRows} from '../src/lib/cost-breakdown.ts';
import {costApi} from './fixtures/cost-api.ts';
import type {UsageEnforcementDiagnostic} from '../src/lib/responses/usage.ts';

test('Cost charts preserve unrounded Other totals and source-specific agent membership',()=>{
 const api=costApi(),summary=parseCostSummary(api.records.summary);
 assert.equal(costModelRows(summary,'package').at(-1)?.cost,4.125);assert.equal(costModelRows(summary,'scoped').at(-1)?.cost,9.125);
 summary.by_agent.reverse();summary.by_agent.push({agent_id:'zero',agent_name:null,cost_usd:0,cost_usd_exact:'0',requests:2});
 assert.deepEqual(costAgentRows(summary,'package').map(row=>row.label),['Synthetic assistant','Synthetic guide','zero']);
 assert.deepEqual(costAgentRows(summary,'scoped').map(row=>row.label),['Synthetic guide','Synthetic assistant']);
});
test('Cost merges diagnostic-only principals, preserves effective zero, and keeps missing diagnostics unknown',()=>{
 const api=costApi(),summary=parseCostSummary(api.records.summary),enforcement=parseCostEnforcement(api.records.enforcement);
 enforcement.principals=[{...enforcement.primary_budget,principal_id:'diagnostic-only',principal_kind:'service',settled_usd:3,settled_usd_exact:'3',cap_usd:0,cap_usd_exact:'0'} as unknown as UsageEnforcementDiagnostic];
 const rows=costUserRows(summary,enforcement,'package'),diagnostic=rows.find(row=>row.userId==='diagnostic-only')!;
 assert.equal(diagnostic.cost,0);assert.equal(diagnostic.month,3);assert.equal(diagnostic.cap,0);assert.equal(diagnostic.remaining,-3);
 const without=costUserRows(summary,null,'package');assert.equal(without[0].diagnostic,null);assert.equal(without[0].month,15);assert.equal(without.some(row=>row.userId==='diagnostic-only'),false);
});
test('Cost sort compares numeric money without mutating authoritative order and leaves unknowns last',()=>{
 const rows=[{name:'ten',cost:10},{name:'two',cost:2},{name:'unknown',cost:null}],value=(row:typeof rows[number])=>row.cost;
 assert.deepEqual(sortedCostRows(rows,{columnId:'cost',direction:'asc'},value).map(row=>row.name),['two','ten','unknown']);
 assert.deepEqual(sortedCostRows(rows,{columnId:'cost',direction:'desc'},value).map(row=>row.name),['ten','two','unknown']);
 assert.deepEqual(rows.map(row=>row.name),['ten','two','unknown']);assert.deepEqual(sortedCostRows(rows,null,value),rows);
});
