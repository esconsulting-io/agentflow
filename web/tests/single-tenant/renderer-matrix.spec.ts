import {expect,test} from '@playwright/test';
import { readFileSync } from 'node:fs';

const cases: {label:string;mdx_source:string;example_data:Record<string,unknown>}[] = JSON.parse(readFileSync(new URL('./renderer-cases.json',import.meta.url),'utf8'));
const api='/api/agentflow/api/v1';
for(const fixture of cases) test('live saved components '+fixture.label,async({page,request})=>{
  test.skip(process.env.AGENTFLOW_LOCAL_LIVE_ARTIFACT!=='1','Requires a disposable tenant and enabled model');
  const agents=await (await request.get(api+'/agents')).json();
  const main=agents.find((agent:{name:string})=>agent.name==='MainAgent');
  const label=fixture.label;
  const catalog=await (await request.get(api+'/agents/'+main.id+'/artifact-types')).json();
  let type=catalog.find((item:{label:string})=>item.label===label);
  if(!type){
    const saved=await request.post(api+'/artifact-types',{data:{...fixture,name:'custom_artifact_'+crypto.randomUUID().replaceAll('-',''),description:label+' display',agent_ids:[main.id]}});
    expect(saved.ok(),(await saved.text()).slice(0,500)).toBeTruthy();
    type=await saved.json();
  }
  expect(type.mdx_source).toBe(fixture.mdx_source);
  await page.goto('/chat/conversations');
  await page.getByRole('button',{name:'New conversation',exact:true}).and(page.locator('[data-action=create]')).click();
  const message=page.getByRole('textbox',{name:'Message',exact:true});
  const sent=page.waitForResponse(r=>r.request().method()==='POST'&&r.url().endsWith('/chat'));
  await message.fill('Display a '+label+' using its saved format. Use exactly these example values: '+JSON.stringify(fixture.example_data));
  await message.press('Enter');
  const id=(await sent).request().postDataJSON().conversation_id;
  const artifacts=async()=>(await (await request.get(api+'/conversations/'+id+'/artifacts')).json());
  await expect.poll(artifacts,{timeout:45000}).toContainEqual(expect.objectContaining({artifact_type:type.name}));
  const [instance]=await artifacts();
  await page.getByRole('button',{name:'Open '+(instance.content.title??label),exact:true}).click();
  const reader=page.locator('acorn-generic-artifact-reader');
  await expect(reader).toBeVisible();
  await expect(reader).not.toContainText('preview unavailable');
  const node=(id:string)=>reader.locator('[data-acorn-renderer-node-id="'+id+'"]');
  for(const match of fixture.mdx_source.matchAll(/<\w+ id="([^"]+)"/g))await expect(node(match[1]!)).toHaveCount(1);
  await page.screenshot({path:test.info().outputPath('opened.png')});
  if(label==='Juniper plots'){
    await expect(reader.locator('acorn-chart')).toHaveCount(8);
    for (const plot of await reader.locator('acorn-chart').all()) {
      await expect(plot).toBeVisible();
      await expect(plot.locator('svg, canvas').first()).toBeAttached();
    }
  }
  if(label==='Saffron schedule'){
    await expect(node('diagram')).toContainText('Ship');
    await expect(node('history')).toContainText('Design kickoff');
    await expect(node('schedule')).toContainText('Design review');
    await node('board').locator('summary').click();
    await node('board').locator('select').selectOption('done');
    await expect.poll(async()=>(await artifacts())[0].content.tasks[0].column).toBe('done');
  }
  if(label==='Indigo forecast'){
    await expect(node('sum')).toContainText('85');
    await node('filter').locator('input').fill('North');
    await expect(node('sum')).toContainText('30');
    await reader.getByRole('tab',{name:'Targets'}).click();
    await expect(node('slider')).toContainText('1 of 2');
    await node('slider').locator('input').press('End');
    await expect(node('slider')).toContainText('0 of 2');
    await reader.getByRole('button',{name:'Next',exact:true}).click();
    await expect(node('progress')).toContainText('80%');
  }
  if(label==='Cobalt controls'){
    await expect(node('subject').locator('input')).toHaveValue('Release');
    await node('checked').locator('input').check();
    await node('choice').locator('select').selectOption('low');
    await expect.poll(async()=>(await artifacts())[0].content.priority).toBe('low');
  }
  if(label==='Quartz response'){
    const receipt=page.waitForResponse(r=>r.url().endsWith('/call-agent'));
    await reader.getByRole('button',{name:'Analyze'}).click();
    const response=await receipt;
    expect(response.ok(),(await response.text()).slice(0,400)).toBeTruthy();
    await expect.poll(async()=>(await artifacts())[0].content.reply,{timeout:60000}).toContain("42");
    await expect(node('answer')).toContainText("42");
  }
  if(label==='Coral review'){
    await expect(node('heading')).toContainText('Mercury');
    await expect(node('reviewer').locator('input')).toBeEditable();
    await page.context().grantPermissions(['clipboard-write','clipboard-read']);
    await node('copy').getByRole('button').click();
    await expect(node('copy')).toContainText('Copied');
    expect(await page.evaluate(()=>navigator.clipboard.readText())).toBe('Mercury');
  }
});
