import {createServer,type Server} from 'node:http';
import type {BrowserContext,Page} from '@playwright/test';
import {callbackFixture} from './auth0-fixture';
import {localOrigin} from './local-origin';
import {sdkChatApi} from '../fixtures/sdk-chat-api';
export async function waitForChatComposer(page: Page) {
 const editor = page.getByRole('textbox', { name: 'Message', exact: true });
 await editor.waitFor({ timeout: 15_000 });
 return editor;
}

/** A real loopback HTTP server retains SSE timing; only Auth0/Core boundaries are synthetic. */
export async function connectLiveChat(context:BrowserContext,page:Page,wire=sdkChatApi(),path="/chat/conversations"){
 const server:Server=createServer(async(request,response)=>{
  const cors={'Access-Control-Allow-Origin':String(request.headers.origin??'http://127.0.0.1:19890'),'Access-Control-Allow-Credentials':'true','Access-Control-Allow-Methods':'GET,POST,PATCH,DELETE,OPTIONS','Access-Control-Allow-Headers':String(request.headers['access-control-request-headers']??'*')};
  if(request.method==='OPTIONS'){response.writeHead(204,cors);response.end();return;}
  const controller=new AbortController();response.on('close',()=>controller.abort());
  try{const chunks:Buffer[]=[];for await(const chunk of request)chunks.push(Buffer.from(chunk));const body=Buffer.concat(chunks);const result=await wire.fetcher('http://sdk.invalid'+request.url,{method:request.method,headers:request.headers as Record<string,string>,...(body.length?{body}:{}),signal:controller.signal});response.writeHead(result.status,{...Object.fromEntries(result.headers),...cors});response.flushHeaders();if(result.body){for await(const chunk of result.body as unknown as AsyncIterable<Uint8Array>){if(response.destroyed)break;response.write(chunk);}}response.end();}catch{if(!response.destroyed){if(response.headersSent)response.destroy();else{response.writeHead(503,cors);response.end();}}}
 });
 await new Promise<void>((resolve,reject)=>{server.once('error',reject);server.listen(0,'127.0.0.1',resolve);});
 const address=server.address();if(!address||typeof address==='string')throw Error('Missing fixture HTTP listener.');
 await context.route('**/api/agentflow/api/v1/**',route=>{const url=new URL(route.request().url());return route.continue({url:`http://127.0.0.1:${address.port}${url.pathname}${url.search}`});});
 const close=async()=>{server.closeAllConnections();await new Promise<void>(resolve=>server.close(()=>resolve()));};
 const destination=new URL(path,localOrigin);
 if(!destination.searchParams.has('provider'))destination.searchParams.set('provider','standalone');
 if(!destination.searchParams.has('scopeType'))destination.searchParams.set('scopeType','tenant');
 try{const auth=await callbackFixture(context);await page.goto(destination.href);await page.getByRole('button',{name:'Sign in',exact:true}).click();await auth.tokenRequested;auth.release();return{wire,close};}catch(error){await close();throw error;}
}
