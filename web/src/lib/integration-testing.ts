import { parseIntegrationTestResult } from "./responses/integrations.ts";
import type { Integration, IntegrationTestResult } from "./responses/integrations.ts";
import {ToolsOperationError} from './tool-settings.ts';

export type IntegrationTestRequest=Readonly<{id:string;reference:string;url:string|null;startedAt:string}>;
export interface IntegrationTestFeedback{ok:boolean;message:string;readbackPending?:boolean;connection?:'Passed this session'|'Failed this session'}

/** The collection and details must describe the same current outcome, including local uncertainty. */
export function integrationConnectionLabel(record:Integration|null,unconfirmed:boolean,result:IntegrationTestFeedback|null=null,fallback='Not tested'):string{
 if(unconfirmed)return 'Result unknown';
 if(result?.readbackPending)return 'Verifying result';
 if(result?.connection)return result.connection;
 return record?.last_tested_at?record.last_test_error?'Failed':'Passed':fallback;
}

export function readIntegrationTest(value:unknown):IntegrationTestResult{
 if(!value||typeof value!=='object'||typeof (value as {ok?:unknown}).ok!=='boolean')throw new ToolsOperationError('The connection test response could not be verified.');
 const result=parseIntegrationTestResult(value);return{ok:result.ok,error:result.ok?null:'Connection failed.'};
}
export const integrationSavedKey=(record:Integration)=>JSON.stringify([record.id,record.revision,record.display_name,record.description,record.base_url,record.auth_scheme,record.auth_header_name,record.auth_query_param,record.slug,record.configured,record.source,record.field_status.map(field=>[field.id,field.configured,field.source,field.last_four])]);
export function integrationExample(record:Integration):string{
 const reference=record.slug??record.id,annotation=reference.replace(/[\r\n*]/g,' '),name=record.display_name.replace(/[\r\n*]/g,' ');let host='api.example.com';try{host=new URL(record.base_url??'https://api.example.com').hostname;}catch{}
 return`import { integration } from "@agentflow/sandbox";\n\n/**\n * @tool\n * @name call_api\n * @description Call ${name}.\n * @integrationDependencies.${annotation} required\n * @allowNet ${host}\n */\nexport async function call_api() {\n  const api = integration.client(${JSON.stringify(reference)});\n  return await api.get("/endpoint");\n}`;
}
