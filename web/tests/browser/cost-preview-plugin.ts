import type {Plugin,PreviewServer,ViteDevServer} from 'vite';
import type {CostFixtureBase} from '../fixtures/cost-api.ts';
import {costReportingApi} from '../fixtures/cost-reporting-api.ts';

export function costPreviewPlugin():Plugin {
 const contexts=new Map<string,ReturnType<typeof costReportingApi>>();
 const configure=(server:ViteDevServer|PreviewServer)=>{
  server.middlewares.use('/demo/cost',async(request,response)=>{
   try {
    const url=new URL(`/demo/cost${request.url??'/host'}`,'http://preview.invalid');
    if(url.pathname.endsWith('/authorizeContext')){response.writeHead(200,{'Content-Type':'application/json','Cache-Control':'no-store'});response.end(JSON.stringify({allowed:true}));return;}
    const base=url.searchParams.get('costFixture')??'P';
    if(!['P','N','XT','XH','XP','XI'].includes(base))throw new Error('Unknown Cost fixture.');
    const identity=[...url.searchParams].filter(([key])=>!['range','days','userId'].includes(key)).sort(([a],[b])=>a.localeCompare(b));
    const key=JSON.stringify(identity);let api=contexts.get(key);
    if(!api){api=costReportingApi(base as CostFixtureBase);contexts.set(key,api);}
    let body='';for await(const chunk of request)body+=chunk;
    const result=await api.fetch(url,request.method??'GET',body?JSON.parse(body):null);
    if('loseResponse'in result&&result.loseResponse){response.destroy();return;}
    response.writeHead(result.status,{'Content-Type':'application/json','Cache-Control':'no-store'});response.end(JSON.stringify(result.json));
   }catch {response.writeHead(400,{'Content-Type':'application/json'});response.end(JSON.stringify({message:'Invalid Cost fixture request.'}));}
  });
 };
 return {name:'cost-preview-fixtures',configureServer:configure,configurePreviewServer:configure};
}
