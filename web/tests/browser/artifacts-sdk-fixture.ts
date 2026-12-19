import type {BrowserContext,Page} from '@playwright/test';
import {callbackFixture} from './auth0-fixture';
import {sdkArtifactsApi} from '../fixtures/sdk-artifacts-api';
export async function connectArtifacts(context:BrowserContext,page:Page,wire=sdkArtifactsApi(),query='provider=standalone&scopeType=tenant'){
 await context.route('**/api/agentflow/api/v1/**',async route=>{
  const request=route.request();try{const response=await wire.fetcher(request.url(),{method:request.method(),headers:request.headers(),body:request.postDataBuffer() as BodyInit | null});await route.fulfill({status:response.status,contentType:response.headers.get('content-type')??'application/json',body:await response.text()}).catch(()=>{});}catch{await route.abort('connectionreset').catch(()=>{});}
 });
 const auth=await callbackFixture(context);await page.goto('/configuration/artifacts?'+query);await page.getByRole('button',{name:'Sign in',exact:true}).click();await auth.tokenRequested;auth.release();return wire;
}
