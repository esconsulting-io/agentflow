import test from 'node:test';
import assert from 'node:assert/strict';
import {costReportingView} from '../src/lib/cost-reporting.ts';
import {parseCostBudget,parseCostHost,parseCostReporting} from '../src/lib/cost.ts';
import {costReportingApi} from './fixtures/cost-reporting-api.ts';
test('portfolio metrics use direct attribution once and refuse invented residuals for missing or excessive totals',()=>{
 const api=costReportingApi(),host=parseCostHost(api.records.host),report=parseCostReporting(api.records.reporting),budget=parseCostBudget(api.records.budget);
 assert.deepEqual(costReportingView(host,report,budget).metrics.map(metric=>metric.value),[110,100.5,210.5]);
 assert.equal(costReportingView(host,{...report,rollups:[]},budget).metrics[1]!.value,null);
 const excess={...report,rollups:[{rollup_schema:'total',cost_usd:50,cost_usd_exact:'50'}]};
 const result=costReportingView(host,excess,budget);assert.equal(result.metrics[1]!.value,null);assert.equal(result.incomplete,true);
});
test('HQ lineage attribution is distinct from funded monthly spend and missing selection is unknown',()=>{
 const api=costReportingApi('XH'),host=parseCostHost(api.records.host),report=parseCostReporting(api.records.reporting),budget=parseCostBudget(api.records.budget);
 assert.deepEqual(costReportingView(host,report,budget).metrics.map(metric=>metric.value),[20,90,110]);assert.equal(budget.primary_budget.recorded_monthly_cost_usd,80);
 assert.deepEqual(costReportingView({...host,target:{...host.target!,subject_id:'missing'}},report,budget).metrics.map(metric=>metric.value),[null,null,null]);
});
test('selected account unspent uses the resolved funder month while stable IDs survive renamed and partial rows',()=>{
 const api=costReportingApi('XP'),host=parseCostHost(api.records.host),report=parseCostReporting(api.records.reporting),budget=parseCostBudget(api.records.budget);
 assert.deepEqual(costReportingView(host,report,budget).metrics.map(metric=>metric.value),[60,125.5,45.5]);
 const row=report.lineage[1]!;row.display_name='Renamed account';row.direct_cost_usd_exact='0.005';
 const view=costReportingView(host,report,budget);assert.equal(view.metrics[0]!.value,.005);assert.equal(view.rows[1]!.key,'cost-account-a');assert.equal(view.rows[1]!.name,'Renamed account');
 delete row.direct_requests;assert.equal(costReportingView(host,report,budget).incomplete,true);
});
