import type {BrowserContext,Page} from '@playwright/test';
import {callbackFixture} from './auth0-fixture';
import {sdkMentionsApi} from '../fixtures/sdk-mentions-api';
export async function connectMentions(context:BrowserContext,page:Page,wire=sdkMentionsApi(),query='provider=standalone&scopeType=tenant'){
 await context.route('**/api/agentflow/api/v1/**',async route=>{
  const request=route.request();try{const response=await wire.fetcher(request.url(),{method:request.method(),headers:request.headers(),body:request.postDataBuffer() as BodyInit | null});await route.fulfill({status:response.status,contentType:'application/json',body:await response.text()}).catch(()=>{});}catch{await route.abort('connectionreset').catch(()=>{});}
 });
 const auth=await callbackFixture(context);await page.goto('/configuration/mentions?'+query);await page.getByRole('button',{name:'Sign in',exact:true}).click();await auth.tokenRequested;auth.release();return wire;
}
