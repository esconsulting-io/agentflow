import type{BrowserContext,Page}from'@playwright/test';
import{callbackFixture}from'./auth0-fixture';
import{sdkSkillsApi}from'../fixtures/sdk-skills-api';
import{captureSkillsBrowserErrors}from'../fixtures/skills/shared';
export async function connectSkills(context:BrowserContext,page:Page,wire=sdkSkillsApi(),query='provider=standalone&scopeType=tenant',path='/configuration/agents'){
 await captureSkillsBrowserErrors(page);
 await context.route('**/api/agentflow/api/v1/**',async route=>{
  const request=route.request();try{const response=await wire.fetcher(request.url(),{method:request.method(),headers:request.headers(),body:request.postDataBuffer() as BodyInit | null});await route.fulfill({status:response.status,contentType:response.headers.get('content-type')??'application/json',body:await response.text()}).catch(()=>{});}catch{await route.abort('connectionreset').catch(()=>{});}
 });
 const auth=await callbackFixture(context);await page.goto(path+'?'+query);await page.getByRole('button',{name:'Sign in',exact:true}).click();await auth.tokenRequested;auth.release();
 if(path!=='/configuration/skills')await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Skills',exact:true}).click();return wire;
}
