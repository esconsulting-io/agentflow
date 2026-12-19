export async function verifyConnectedArtifacts(page, oracle) {
  const passed=[];
  const check=(name,condition)=>{if(!condition)throw Error('Connected Artifacts check failed: '+name);passed.push(name);};
  const search=page.getByRole('searchbox',{name:'Search artifact types',exact:true});
  await search.fill(oracle.label);
  const table=page.getByRole('table',{name:'Artifact types',exact:true});
  check('one exact saved type in real catalog',await table.getByRole('row').count()===2);
  const opener=page.getByRole('button',{name:'View '+oracle.label+' details',exact:true});
  const availability=page.getByRole('switch',{name:'Make '+oracle.label+' available',exact:true});
  check('server availability after re-entry',await availability.evaluate(node=>node.checked??node.getAttribute('aria-checked')==='true')===oracle.available);
  await opener.click();
  const title=page.getByRole('heading',{name:oracle.title,exact:true}).first();
  await title.waitFor({state:'visible'});
  check('saved example is rendered',await title.isVisible());
  check('saved source and example survived',await page.getByText(oracle.summary,{exact:true}).isVisible());
  await page.getByRole('tab',{name:'Agent instructions',exact:true}).click();
  const instructions=await page.getByRole('tabpanel',{name:'Agent instructions',exact:true}).innerText();
  check('teaching prompt uses durable type name',instructions.includes(oracle.typeName));
  check('teaching prompt uses edited example',instructions.includes(oracle.title));
  await page.getByRole('button',{name:'Close artifact details',exact:true}).click();
  check('query survives details',await search.evaluate(node=>node.value)===oracle.label);
  check('focus returns to saved type',await opener.evaluate(node=>node===document.activeElement));
  return passed;
}
