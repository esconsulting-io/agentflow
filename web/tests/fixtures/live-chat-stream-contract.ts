// Adapted from SNC-SPA's committed liveStreamContract.json and live-delta tests at
// 66a630e7cb610f07703fcff569897c480fe40c71. Only the HTTP boundary is synthetic.
import {savedChatId} from './sdk-chat-api.ts';
const root={call_id:'root-call',root_call_id:'root-call'};
const tool={call_id:'tool-call',parent_call_id:'root-call',root_call_id:'root-call'};
export const liveChatStreamContract:Record<string,unknown>[]=[
 {...root,type:'start',seq:1,content:{name:'MainAgent',role:'agent',input:'Read my notes'},metadata:{display_name:'Main'}},
 {...tool,type:'start',seq:2,content:{name:'read_notes',role:'tool',input:{source:'notes'}},metadata:{display_name:'Read notes'}},
 {...tool,type:'delta',seq:3,content:{type:'tool_progress',phase:'searching',status:'Searching notes'},metadata:{content_type:'tool_progress',live_output:true}},
 {...tool,type:'delta',seq:4,content:{type:'tool_progress',phase:'summarizing',status:'Summarizing notes'},metadata:{content_type:'tool_progress',live_output:true}},
 {...tool,type:'delta',seq:5,content:{type:'tool_result_delta',result_type:'partial_text',text:'First visible result'},metadata:{content_type:'tool_result_delta',live_output:true}},
 {...tool,type:'delta',seq:6,content:{type:'tool_result_delta',result_type:'partial_text',text:'Latest visible result'},metadata:{content_type:'tool_result_delta',live_output:true}},
 {...root,type:'delta',seq:7,content:{type:'artifact_progress',artifact_id:'report-live',artifact_type:'report',status:'Writing the report'},metadata:{content_type:'artifact_progress',live_output:true}},
 {...root,type:'delta',seq:8,content:{type:'artifact_result_delta',artifact_id:'report-live',artifact_type:'report',conversation_id:savedChatId,content:{title:'Notes report',content_preview:'New streamed section.'}},metadata:{content_type:'artifact_result_delta',live_output:true}},
 {...tool,type:'end',seq:9,content:{result:'Read the notes',duration:1},metadata:{content_type:'json',display_name:'Notes ready'}},
 {...root,type:'delta',seq:10,content:'Hello from Core',metadata:{content_type:'text'}},
 {...root,type:'end',seq:11,content:{role:'agent',result:'Hello from Core'}},
];
